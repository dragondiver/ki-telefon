"""Spotify-Connect-Steuerung mit Duo-Konto-Kaskade.

Lädt pro Konto das von scripts/spotify_auth.py erzeugte Refresh-Token, holt
sich bei Bedarf ein frisches Access-Token und steuert die Wiedergabe auf
einem Connect-Gerät (Feld `geraet`: Evoke Play als Vorgabe, die Anlage oder der
Mac). Evoke und Anlage werden per Namensteil gesucht, der Mac auch, wenn sein
Name gesetzt ist, sonst als einziges Gerät vom Typ Computer.

Kontowahl läuft NICHT über Stimmerkennung, sondern in drei Stufen:
  1. The caller says their name during the call -> valid for the call. The phone does not ask.
  2. Selbstnennung im Wunsch ("Hier Paula, spiel ...") -> Name daraus.
  3. Unbekannt: Playlist in beiden Konten suchen. Genau ein Treffer -> spielt.
     Mehrere -> Rückfrage. Keiner -> Rückfrage.

Stufen 1+2 macht der System-Prompt, Stufe 3 dieser Handler.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path

import httpx
from dotenv import load_dotenv

from kitelefon.agents.spotify_login import records_playback, warns_before_expiry
from kitelefon.personen import SPOTIFY_KONTEN

load_dotenv()
log = logging.getLogger(__name__)

TOKEN_URL = "https://accounts.spotify.com/api/token"
API = "https://api.spotify.com/v1"
REPO = Path(__file__).resolve().parents[3]

# Namen aus der .env (SPOTIFY_ACCOUNT_1/2), dieselbe Quelle wie der Prompt (#149).
ACCOUNT_NAMES = {"1": SPOTIFY_KONTEN[0], "2": SPOTIFY_KONTEN[1]}
EVOKE_NAME = os.getenv("SPOTIFY_DEVICE_NAME", "Evoke Play")
ANLAGE_NAME = os.getenv("SPOTIFY_DEVICE_NAME_ANLAGE", "Anlage")
# Stands in for the name when none is configured for the Mac: find_device then
# takes the only device of type "Computer".
MAC_BY_TYPE = "type:computer"


def _mac_geraet(configured: str) -> str:
    return configured.strip() or MAC_BY_TYPE


MAC_NAME = _mac_geraet(os.getenv("SPOTIFY_DEVICE_NAME_MAC", ""))
KNOWN_ACCOUNTS = list(dict.fromkeys(ACCOUNT_NAMES.values()))

# Das Gerät ist ein Parameter des Werkzeugs, das Konto folgt der Person
# (telefon-ai#60). Wert des Schema-Felds `geraet` -> Connect-Gerätename, der
# in find_device per Namensteil gesucht wird (Mac ohne Namen: per Typ). Vorgabe
# ist der Evoke; Anlage und Mac nur, wenn der Anrufer sie ausdrücklich nennt.
STANDARD_GERAET = "evoke"
GERAETE: dict[str, str] = {"evoke": EVOKE_NAME, "anlage": ANLAGE_NAME, "mac": MAC_NAME}
# Gesprochene Form für die Ansagen: (Nominativ, Dativ nach "auf").
_GERAET_WORTE: dict[str, tuple[str, str]] = {
    "evoke": ("der Evoke", "dem Evoke"),
    "anlage": ("die Anlage", "der Anlage"),
    "mac": ("der Mac", "dem Mac"),
}

# Gesprochene Namen des Lautsprechers. Seit dem Feld `geraet` gehören sie
# nicht mehr in den Suchbegriff — sagt das Modell trotzdem "auf dem Evoke
# Play" mit, fliegt das hier raus. Am 16.09.2026 wurde daraus
# `playlist="Evoke Play"` und Spotify spielte "That Two Can Play" (#65).
# Längere Namen zuerst, damit "Evoke Play" nicht als "Evoke" + Rest " Play"
# übrig bleibt.
DEVICE_NAMES: tuple[str, ...] = tuple(
    sorted({EVOKE_NAME, ANLAGE_NAME, "Evoke Play", "Evoke", "Anlage"}, key=len, reverse=True)
)

# The Mac is only removed as a place ("auf dem Mac"), never as a bare word:
# "Fleetwood Mac" and "Mac Miller" are names. For the same reason MAC_NAME is
# not part of DEVICE_NAMES. Applied only when the Mac is the chosen device, and
# "am Rechner"/"am Computer" do not count: both occur in song titles (#121).
_MAC_ORTSANGABE = re.compile(
    r"\b(?:(?:auf\s+(?:dem|den|meinem|meinen)|an\s+meinem)\s+(?:Rechner|Computer)"
    r"|(?:auf\s+(?:dem|den|meinem|meinen)|an\s+meinem|am)\s+"
    r"i?Mac(?:[\s-]?Book)?(?:\s+(?:Pro|Air|mini))?)\b",
    re.IGNORECASE,
)


def _geraet_key(device_name: str) -> str:
    """Connect-Gerätename zurück auf den Schema-Wert, für die Ansagen."""
    for key, name in GERAETE.items():
        if name == device_name:
            return key
    return STANDARD_GERAET


def _auf_dem(geraet: str) -> str:
    return "auf " + _GERAET_WORTE.get(geraet, _GERAET_WORTE[STANDARD_GERAET])[1]


# Findet Spotify zu einem Namen nichts, ist er meist falsch verstanden. Das
# Modell soll dann nachfragen und nicht etwas anderes spielen und es als
# Erfolg ansagen (#29).
NICHTS_GEFUNDEN_HINWEIS = (
    "Es läuft nichts. Hat der Anrufer diesen Namen genannt, sag ihm, was du "
    "verstanden hast, und frag einmal nach. Spiel nichts anderes und sag "
    "keinen Erfolg an."
)


def _nichts_gefunden(ack: str) -> dict:
    return {"ok": False, "ack": ack, "hinweis": NICHTS_GEFUNDEN_HINWEIS}


class SpotifyMacUnklar(Exception):
    """Several devices of type "Computer" and no name set: do not guess (#121)."""

    def __init__(self, namen: list[str]) -> None:
        self.namen = namen
        super().__init__(f"mehrere Computer: {', '.join(namen)}")

    @property
    def ack(self) -> str:
        liste = ", ".join(self.namen[:-1]) + f" und {self.namen[-1]}"
        return (
            f"Ich sehe bei Spotify mehrere Computer: {liste}. "
            "Welcher davon der Mac ist, weiß ich nicht, darum spiele ich nichts."
        )


def _nicht_erreichbar(geraet: str, account: str) -> dict:
    """Das Gerät steht nicht in der Geräteliste dieses Kontos.

    Gemessen am 16.09.2026: /me/player/devices listet je Konto nur die
    Geräte, die dieses Konto zuletzt angesprochen hat, und eine Übernahme
    ist weder per Web-API noch per Home Assistant möglich. Zeroconf-addUser
    scheitert mit unserer App-ID (ERROR-LOGIN-FAILED, gemessen 18.09.2026).
    Entscheidung 18.09.2026 (telefon-ai#60): statt Übernahme sagt das Telefon
    dem Anrufer, was zu tun ist — einmal in der Spotify-App auf dem iPhone
    das Gerät wählen, danach kennt es das Konto. `grund` sagt dem Handler,
    dass hier kein Rückfall auf Titel- oder Künstlersuche mehr hilft — das
    Gerät fehlt, nicht der Treffer.
    """
    if geraet == "mac":
        # The Mac is listed only while its Spotify app is open (measured
        # 28.12.2026), so the iPhone advice below does not apply.
        return {
            "ok": False,
            "ack": (
                f"Im Konto von {account.capitalize()} sehe ich den Mac nicht. "
                "Dafür muss auf dem Mac die Spotify-App geöffnet sein."
            ),
            "grund": "geraet",
        }
    nominativ, dativ = _GERAET_WORTE.get(geraet, _GERAET_WORTE[STANDARD_GERAET])
    satzanfang = nominativ[0].upper() + nominativ[1:]  # capitalize() macht "Die anlage"
    return {
        "ok": False,
        "ack": (
            f"{satzanfang} kennt das Konto von {account.capitalize()} noch nicht. "
            f"Bitte verbinde dich einmalig mit deinem iPhone in der Spotify-App mit {dativ}, "
            "danach klappt es auch übers Telefon."
        ),
        "grund": "geraet",
    }


# Spotifys algorithmische Playlists sind seit der API-Änderung vom November
# 2024 für Drittanbieter-Apps nicht mehr erreichbar: /me/playlists listet sie
# nicht, /search liefert nur Kopien fremder Nutzer, und ein Shortcut auf die
# alte ID bekommt 404. Also gar nicht erst suchen (telefon-ai#66).
ALGORITHMIC_PLAYLISTS: tuple[str, ...] = ("daylist", "discover weekly", "release radar")

# Wie lange nach dem PUT gewartet wird, bevor /me/player gelesen wird, und
# wie oft. Spotify braucht einen Moment, bis der Player den neuen Kontext
# meldet. Tests setzen VERIFY_WAIT auf 0.
VERIFY_WAIT = 1.0
VERIFY_ATTEMPTS = 3


class SpotifyAuthError(Exception):
    """Die Anmeldung eines Kontos ist hin — Spotify selbst ist erreichbar.

    Eigener Typ, weil das etwas völlig anderes ist als ein Netzproblem und
    eine andere Antwort verlangt: hier hilft kein Abwarten, sondern nur
    ein neues `scripts/spotify_auth.py --account <name>`. Vorher fiel beides
    unter httpx.HTTPError und das Telefon sagte "Spotify antwortet gerade
    nicht", während Spotify tadellos antwortete.
    """

    def __init__(self, account: str, grund: str) -> None:
        self.account = account
        self.grund = grund
        super().__init__(f"{account}: {grund}")

    @property
    def ack(self) -> str:
        return (
            f"Die Spotify-Anmeldung für {self.account.capitalize()} ist abgelaufen. "
            f"Sie muss am Rechner neu eingerichtet werden."
        )


class SpotifyPlayRejected(Exception):
    """Spotify hat den PUT mit 204 quittiert, der Player zeigt aber etwas anderes.

    Gemessen am 16.09.2026 (telefon-ai#66): ein PUT auf eine tote Playlist-ID
    bekommt 204, und /me/player zeigt danach unverändert den alten Titel mit
    `context: null`. Der Statuscode sagt also nichts über Erfolg — nur die
    Messung danach. Eigener Typ, damit die Handler das von "Evoke nicht
    erreichbar" (find_device → None) unterscheiden können.
    """

    def __init__(self, uri: str, gesehen: str | None = None, geraet: str = STANDARD_GERAET) -> None:
        self.uri = uri
        self.gesehen = gesehen
        self.geraet = geraet
        super().__init__(f"{uri} nicht angenommen, Player zeigt {gesehen!r}")

    @property
    def ack(self) -> str:
        art = self.uri.split(":")[1] if self.uri.count(":") >= 2 else ""
        was, pronomen = {
            "playlist": ("die Playlist", "sie"),
            "artist": ("den Künstler", "ihn"),
            "album": ("das Album", "es"),
            "track": ("den Titel", "ihn"),
        }.get(art, ("das", "es"))
        geraet = _GERAET_WORTE.get(self.geraet, _GERAET_WORTE[STANDARD_GERAET])[0]
        return f"Spotify hat {was} nicht angenommen — {geraet} spielt {pronomen} nicht."


class SpotifyPlayFailed(Exception):
    """Spotify refused the play call itself (status other than 200/202/204).

    Not to be confused with a missing device (find_device returns None) or with
    SpotifyPlayRejected (accepted, but the player shows something else).
    """

    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"play refused: HTTP {status}")

    @property
    def ack(self) -> str:
        if self.status == 429:
            return "Spotify bekommt gerade zu viele Anfragen. Versuch es gleich noch einmal."
        return "Spotify hat das Abspielen abgelehnt, ich konnte nichts starten."


# `grund` stops the fallback chain: another search would not help, and its
# "nothing found" would replace the true message.
def _abgelehnt(exc: SpotifyPlayFailed | SpotifyPlayRejected) -> dict:
    return {"ok": False, "ack": exc.ack, "error": str(exc), "grund": "abgelehnt"}


def _keine_antwort(exc: httpx.HTTPError) -> dict:
    return {
        "ok": False,
        "ack": "Spotify antwortet gerade nicht.",
        "error": str(exc),
        "grund": "fehler",
    }


# Shortcuts für Playlists, die nicht in /me/playlists auftauchen (z.B. von
# anderen Nutzern geteilte Listen). Spotifys eigene algorithmische Listen
# (Daylist, Discover Weekly, Release Radar) gehören NICHT mehr hierher, siehe
# ALGORITHMIC_PLAYLISTS.
# Format: { "<konto>": { "<gesprochener-name>": "spotify:playlist:<id>" } }
SHORTCUTS_PATH = REPO / "playlists.json"

# Einmal pro Prozess werden die Shortcut-IDs gegen /playlists/{id} geprüft,
# damit ein toter Eintrag im Journal auffällt, statt am Telefon als "läuft
# jetzt" zu erscheinen (die Daylist-ID lag monatelang tot in playlists.json).
_shortcuts_geprueft = False
_pruef_task: asyncio.Task | None = None


def _load_shortcuts() -> dict[str, dict[str, str]]:
    if not SHORTCUTS_PATH.exists():
        return {}
    try:
        return json.loads(SHORTCUTS_PATH.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        log.warning("playlists.json kaputt: %s", exc)
        return {}


def _shortcut_uri(account: str, query: str) -> str | None:
    """Erstes Shortcut, dessen Key als Teilstring im query vorkommt (oder umgekehrt)."""
    by_account = _load_shortcuts().get(account, {})
    q = query.lower()
    for name, uri in by_account.items():
        if name.startswith("_"):
            continue  # "_doc" und Co. aus dem Beispiel
        n = name.lower()
        if n == q or n in q or q in n:
            return uri
    return None


async def _pruefe_shortcuts(client: httpx.AsyncClient) -> None:
    """Jede Shortcut-ID einmal per GET /playlists/{id} prüfen, tote Einträge loggen.

    Blockiert nichts und wirft nichts: ein Fehler beim Prüfen ist nur eine
    Logzeile, kein Grund, den Musikwunsch scheitern zu lassen.
    """
    for account, eintraege in _load_shortcuts().items():
        if account.startswith("_") or not isinstance(eintraege, dict):
            continue
        try:
            acct = _get_account(account)
        except FileNotFoundError:
            continue
        for name, uri in eintraege.items():
            if name.startswith("_"):
                continue
            playlist_id = str(uri).rsplit(":", 1)[-1]
            try:
                r = await client.get(
                    f"{API}/playlists/{playlist_id}",
                    headers=await acct._headers(client),
                    params={"fields": "id"},
                    timeout=15,
                )
            except (httpx.HTTPError, SpotifyAuthError) as exc:
                log.warning(
                    "playlists.json: Shortcut '%s' (%s) für %s nicht prüfbar: %s",
                    name,
                    uri,
                    account,
                    exc,
                )
                continue
            if r.status_code == 404:
                log.warning(
                    "playlists.json: Shortcut '%s' für %s zeigt auf eine tote Playlist (%s, 404)",
                    name,
                    account,
                    uri,
                )
            elif r.status_code >= 400:
                log.warning(
                    "playlists.json: Shortcut '%s' (%s) für %s nicht prüfbar: HTTP %d",
                    name,
                    uri,
                    account,
                    r.status_code,
                )


async def _pruefe_shortcuts_im_hintergrund() -> None:
    try:
        async with httpx.AsyncClient() as client:
            await _pruefe_shortcuts(client)
    except Exception as exc:  # noqa: BLE001 — Prüfung darf nie etwas reißen
        log.warning("Shortcut-Prüfung abgebrochen: %s", exc)


def _shortcuts_einmal_pruefen() -> None:
    """Beim ersten Musikwunsch des Prozesses die Prüfung anstoßen, ohne zu warten."""
    global _shortcuts_geprueft, _pruef_task
    if _shortcuts_geprueft:
        return
    _shortcuts_geprueft = True
    if not _load_shortcuts():
        return
    _pruef_task = asyncio.create_task(_pruefe_shortcuts_im_hintergrund())


_WORT = re.compile(r"\w+", re.UNICODE)


def _ohne_geraetenamen(query: str, geraet: str = STANDARD_GERAET) -> str:
    """Bekannte Lautsprechernamen (samt "auf dem/der/den" davor) aus dem Suchbegriff entfernen."""
    text = _MAC_ORTSANGABE.sub(" ", query) if geraet == "mac" else query
    for name in DEVICE_NAMES:
        muster = re.compile(
            r"(?:\b(?:auf|am|im)\s+(?:dem|der|den|die|das)?\s*)?\b" + re.escape(name) + r"\b",
            re.IGNORECASE,
        )
        text = muster.sub(" ", text)
    return " ".join(text.split())


def _woerter(text: str, mindestlaenge: int = 3) -> set[str]:
    """The words of `text` that can prove a match, normalised by _normwoerter.

    Filler words count only in a name made of nothing else ("The The"). The
    length is that of the word as written, so that "Joe" does not drop out. An
    apostrophe counts both ways: "O'Connor" gives "oconnor" and "connor".
    """
    woerter: set[str] = set()
    for fassung in (_APOSTROPHE.sub("", text), _APOSTROPHE.sub(" ", text)):
        kern = set(_normwoerter(fassung))
        woerter |= {
            n
            for w in _WORT.findall(fassung)
            if len(w) >= mindestlaenge
            for n in _normwoerter(w)
            if n in kern
        }
    return woerter


def _passt_zum_wunsch(query: str, *kandidaten: str) -> bool:
    """Enthält Titel oder Künstler den Suchbegriff erkennbar?

    Wortüberlappung, case-insensitiv, nur Wörter ab 3 Zeichen und ohne
    Füllwörter; mindestens ein Wort des Wunsches muss in einem Kandidaten
    vorkommen. Spotify liefert
    zu fast allem einen ersten Song — "Evoke Play" → "That Two Can Play" —
    darum reicht "es gibt einen Treffer" nicht als Beleg.
    """
    gesucht = _woerter(query)
    gefunden: set[str] = set()
    for k in kandidaten:
        gefunden |= _woerter(k)
    if gesucht & gefunden:
        return True
    if any(_kuerzel_im_wunsch(query, k) for k in kandidaten):
        return True
    # "Die Da!?! - Remastered" has no word that counts. Without its addition it must be the
    # whole wish: "Go - Original Mix" is not "Go West".
    wunsch = "".join(_WORT.findall(query)).lower()
    return bool(wunsch) and any(
        "".join(_WORT.findall(_ohne_zusatz(k))).lower() == wunsch for k in kandidaten
    )


def _kuerzel_im_wunsch(query: str, kandidat: str) -> bool:
    """Kürzel wie "AC/DC" oder "T.N.T." bestehen nur aus Wörtern unter 3 Zeichen.

    Die Wortüberlappung sieht sie nicht — am 03.10.2026 fand Spotify zu "AC/DC"
    und "T.N.T." jeweils den richtigen Treffer, und er wurde als "nicht ähnlich
    genug" verworfen. Darum zusätzlich: der Kandidat, ohne Satzzeichen
    zusammengezogen ("tnt", "acdc"), muss einer zusammenhängenden Wortfolge des
    Wunsches entsprechen. Gleichheit, nicht Enthaltensein: "ab" soll nicht zu
    "Abba" passen.
    """
    zeichen = "".join(_WORT.findall(kandidat)).lower()
    if len(zeichen) < 2:
        return False
    teile = [w.lower() for w in _WORT.findall(query)]
    # A title or artist called "The" or "On" is no match for a wish that merely
    # contains that word.
    if zeichen in _FUELLWOERTER and len(teile) > 1:
        return False
    for anfang in range(len(teile)):
        folge = ""
        for ende in range(anfang, len(teile)):
            folge += teile[ende]
            if folge == zeichen:
                return True
            if len(folge) >= len(zeichen):
                break
    return False


# Wie viele Treffer die Titelsuche holt, um daraus den passenden zu waehlen.
TRACK_KANDIDATEN = 10

# kind='mix' (#116): at most this many titles, this many searches at once, and
# this long for the whole search phase. Someone is waiting on the line, and
# Elektra's remote call has to cover the play and _verify_playback as well.
MIX_MAX_TITEL = 15
MIX_PARALLEL = 4
MIX_SUCHFRIST_S = 8.0

# Unlike after an unknown name from the caller, the model picked these titles
# itself, so it may try once more without asking.
MIX_NICHTS_GEFUNDEN_HINWEIS = (
    "Es läuft nichts. Wähle einmal andere Titel und ruf spotify_play noch einmal "
    "mit kind='mix' auf. Findet sich wieder nichts, sag dem Anrufer ehrlich, dass "
    "es nicht geklappt hat."
)

# Words that prove nothing about a match.
_FUELLWOERTER = frozenset(
    "a an the and of on in to for from with der die das ein eine und von "
    "le la les el los las il".split()
)
# Kinds of ensemble: sharing only these does not make it the same artist.
_GATTUNGSWOERTER = frozenset(
    "orchestra orchester orchestre orquesta band ensemble choir chorus chor "
    "group trio quartet quintet singers".split()
)
_KLAMMERN = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_APOSTROPHE = re.compile("['\u2019\u00b4`]")
# An addition with one of these names an edition or a guest, not another piece.
_AUSGABEWOERTER = frozenset(
    "remaster remastered live version mono stereo edit remix mix feat featuring".split()
)
_FEAT_IM_TITEL = re.compile(r"\s(?:feat\.|featuring)\s.*", re.IGNORECASE)
# In the artist field: a guest credit, and a backing band ("X and the Y").
_FEAT_KUENSTLER = re.compile(r"[\s(]+(?:feat\.?|ft\.?|featuring)\s+", re.IGNORECASE)
_BEGLEITUNG = re.compile(r"\s+(?:and|und|&)\s+(?:the|die|his|her)\s+", re.IGNORECASE)


# The additions of classical titles: "Symphony No. 5 in C Minor, Op. 67: I. Allegro".
_TONART = re.compile(
    r"(?:\s+in)?\s+\b(?:[a-h](?:is|es)?|es|as)(?:[\s-](?:sharp|flat))?[\s-](?:major|minor|dur|moll)\b",
    re.IGNORECASE,
)
# Catalogue number. "K" and "D" are upper case only, "D" needs a dot or three digits.
_WERKNUMMER = re.compile(
    r",?\s*\b(?:(?i:op|opus|kv|bwv|rv|hwv|woo|hob)\b\.?|K\.|K(?=\s\d)|D\.|D(?=\s\d{3}))"
    r"\s*(?:[IVXL]+[:/])?\d+[a-z]?\b(?P<nr>\s*,?\s*(?i:no|nr)\b\.?\s*\d+)?"
)
_NUMMER = re.compile(r"\b(?:no|nr)\b\.?\s*\d", re.IGNORECASE)
# ": II. Andante" or " - 2. Adagio" up to the end.
_SATZ = re.compile(r"\s*(?P<trenner>:|\s[-\u2013])\s*(?:[IVX]+|\d{1,2})\.(?:\s.*)?$")
_KOMPONIST = re.compile(r"^(?:[^\W\d_]+(?:\.\s*|[\s-]+)){0,4}[^\W\d_]+:\s+")


def _normwoerter(text: str) -> list[str]:
    """Comparable words: no case, accents, apostrophes or filler words.

    "ae", "oe" and "ue" collapse to the vowel, so that "Aerzte", "Ärzte" and
    "Arzte" are equal. Both sides go through here, so "blue" still equals "blue".
    """
    zerlegt = unicodedata.normalize("NFKD", _APOSTROPHE.sub("", text).casefold())
    glatt = "".join(z for z in zerlegt if not unicodedata.combining(z))
    glatt = re.sub(r"([aou])e", r"\1", glatt)
    woerter = _WORT.findall(glatt)
    return [w for w in woerter if w not in _FUELLWOERTER] or woerter


def _ohne_zusatz(titel: str) -> str:
    """Title without bracketed parts, " - Remastered" kind of suffix and "feat." credit."""
    kurz = _FEAT_IM_TITEL.sub("", _KLAMMERN.sub(" ", titel).split(" - ")[0]).strip()
    return kurz or titel


def _ist_ausgabe(zusatz: str) -> bool:
    return not _AUSGABEWOERTER.isdisjoint(_WORT.findall(zusatz.casefold()))


def _ohne_ausgaben(titel: str) -> str:
    """Title without the additions that only name an edition or a guest."""
    text = _KLAMMERN.sub(lambda m: " " if _ist_ausgabe(m.group()) else m.group(), titel)
    erster, *rest = _FEAT_IM_TITEL.sub("", text).split(" - ")
    return " - ".join([erster, *(z for z in rest if not _ist_ausgabe(z))])


def _werkfassungen(wunsch: str, gefunden: str) -> list[str]:
    """A found classical title without the additions the wish does not mention.

    Key, catalogue number and movement are dropped, each only if the wish says
    nothing about it. The second entry, if any, also lacks the composer in
    front; that is only removed from a title that had such an addition. Only
    for a title that holds every wanted word, see _titel_punkte.
    """
    kurz = gefunden
    satz = _SATZ.search(kurz)
    if satz and not _SATZ.search(wunsch):
        kurz = kurz[: satz.start()]
    if not _TONART.search(wunsch):
        kurz = _TONART.sub("", kurz)
    if not _WERKNUMMER.search(wunsch):
        # "Op. 8 No. 1" belongs to the catalogue number if a "No." came before;
        # otherwise it is the piece's own number ("Nocturne, Op. 9 No. 2").
        kurz = _WERKNUMMER.sub(
            lambda m: "" if _NUMMER.search(m.string[: m.start()]) else (m["nr"] or ""), kurz
        )
    if kurz == gefunden:
        return [gefunden]
    ohne_komponist = _KOMPONIST.sub("", kurz)
    return [kurz] if ohne_komponist == kurz else [kurz, ohne_komponist]


def _andere_tonart(wunsch: str, gefunden: str) -> bool:
    """True if both name a key and the keys differ."""
    tonart, tonart_da = _TONART.search(wunsch), _TONART.search(gefunden)
    if not (tonart and tonart_da):
        return False
    return _normwoerter(tonart.group()) != _normwoerter(tonart_da.group())


def _widerspricht(wunsch: str, gefunden: str) -> bool:
    """True if numbers or the wanted title's own additions rule a found title out.

    "No. 5" is not "No. 9", and "Seasons - Spring" is not "Seasons - Winter".
    Edition additions on either side ("- 2004 Remaster", "(Live)") do not count.
    """
    gesucht, da = _ohne_ausgaben(wunsch), _ohne_ausgaben(gefunden)
    zahlen, zahlen_da = set(re.findall(r"\d+", gesucht)), set(re.findall(r"\d+", da))
    if zahlen and zahlen_da and not (zahlen <= zahlen_da or zahlen_da <= zahlen):
        return True
    zusaetze = _KLAMMERN.findall(gesucht) + _KLAMMERN.sub(" ", gesucht).split(" - ")[1:]
    woerter = {w for z in zusaetze for w in _normwoerter(z)}
    return bool(woerter) and len(woerter & set(_normwoerter(gefunden))) * 2 <= len(woerter)


def _titel_punkte(wunsch: str, gefunden: str) -> float | None:
    """How well a found title fits the wanted one, None if it does not.

    More than half of the wanted words must occur, and they must make up at
    least half of the found title ("Go" is not "Go Your Own Way"). The found
    title is tried without additions, with its brackets and in full. Its
    classical short forms count only if the full title holds every wanted word,
    so that a wish for one movement or piece does not get another one. A title
    with a movement after a colon is ruled out otherwise. Contradicting numbers,
    keys or additions rule it out too; numbers are read from the short form, so
    that "Op. 5" is not taken for "No. 5".
    """
    gesucht = _normwoerter(_ohne_zusatz(wunsch))
    vollstaendig = set(_normwoerter(_ohne_ausgaben(wunsch))) <= set(_normwoerter(gefunden))
    satz = _SATZ.search(gefunden)
    if satz and satz["trenner"] == ":" and not vollstaendig:
        return None
    werk = _werkfassungen(wunsch, gefunden) if vollstaendig else [gefunden]
    if not gesucht or _andere_tonart(wunsch, gefunden) or _widerspricht(wunsch, werk[0]):
        return None
    beste: float | None = None
    fassungen: list[str] = []
    for basis in dict.fromkeys([gefunden, *werk]):
        mit_klammern = _FEAT_IM_TITEL.sub("", basis.split(" - ")[0])
        fassungen += [_ohne_zusatz(basis), mit_klammern, basis]
    for fassung in fassungen:
        woerter = _normwoerter(fassung)
        if "".join(woerter) == "".join(gesucht):
            return 2.0
        gemeinsam = set(gesucht) & set(woerter)
        anteil = len(gemeinsam) / len(set(gesucht))
        if anteil > 0.5 and len(gemeinsam) * 2 >= len(set(woerter)):
            beste = max(anteil, beste or 0.0)
    return beste


def _kuenstler_punkte(wunsch: str, namen: list[str]) -> int | None:
    """Like _namen_punkte, but a main artist alone is enough.

    "X feat. Y" is matched by X. In "X and the Y", X must be a listed artist's
    whole name: a surname alone would let "Derek and the Dominos" pass as
    "Bo Derek".
    """
    punkte = [_namen_punkte(wunsch, namen)]
    haupt, *gaeste = _FEAT_KUENSTLER.split(wunsch, maxsplit=1)
    if gaeste:
        punkte.append(_namen_punkte(haupt, namen))
    front, *band = _BEGLEITUNG.split(wunsch, maxsplit=1)
    if band and any(_normwoerter(front) == _normwoerter(n) for n in namen):
        punkte.append(1)
    return max((p for p in punkte if p is not None), default=None)


def _namen_punkte(wunsch: str, namen: list[str]) -> int | None:
    """2 for the same name, 1 for a matching one, None for somebody else.

    A single wanted word must be the last word of the name (the surname), so a
    first name alone does not match. Of several words, more than half must
    occur, or all of them across the listed artists. Kinds of ensemble are
    left out of both sides.
    """

    def kern(text: str) -> list[str]:
        woerter = _normwoerter(text)
        return [w for w in woerter if w not in _GATTUNGSWOERTER] or woerter

    gesucht = kern(wunsch)
    if not gesucht:
        return None
    ganz = "".join(_normwoerter(wunsch))
    if any("".join(_normwoerter(n)) == ganz for n in namen):
        return 2
    alle: set[str] = set()
    for name in namen:
        woerter = kern(name)
        if not woerter:
            continue
        alle |= set(woerter)
        if "".join(woerter) == "".join(gesucht):
            return 1
        if len(gesucht) == 1:
            if woerter[-1] == gesucht[0]:
                return 1
        elif len(set(gesucht) & set(woerter)) * 2 > len(set(gesucht)):
            return 1
    if len(gesucht) > 1 and set(gesucht) <= alle:
        return 1
    return None


def _passender_treffer(titel: str, kuenstler: str, items: list[dict]) -> dict | None:
    """The candidate whose title AND artist match, or None.

    The closest artist wins, then the closest title, then Spotify's order.
    """
    bester: dict | None = None
    beste_punkte = (0, 0.0)
    for t in items:
        titel_punkte = _titel_punkte(titel, t.get("name", ""))
        if titel_punkte is None:
            continue
        namen = [a.get("name", "") for a in t.get("artists", [])]
        kuenstler_punkte = _kuenstler_punkte(kuenstler, namen)
        if kuenstler_punkte is None:
            continue
        punkte = (kuenstler_punkte, titel_punkte)
        if punkte > beste_punkte:
            bester, beste_punkte = t, punkte
    return bester


def _beste_wahl(query: str, items: list[dict]) -> dict:
    """Aus Spotifys Trefferliste den Titel waehlen, der zum Wunsch passt.

    Spotify sortiert nach eigener Beliebtheit, nicht nach dem Wunsch: zu
    "TNT AC/DC" kam am 03.10.2026 "Thunderstruck" auf Platz 1, T.N.T. stand
    weiter hinten. Der Titel zaehlt doppelt, der Kuenstler einfach; bei
    Gleichstand gewinnt die Reihenfolge von Spotify. Passt keiner, bleibt es
    beim ersten — die Aehnlichkeitspruefung danach entscheidet wie bisher.
    """
    bester, beste_punkte = items[0], 0
    for t in items:
        punkte = 0
        if _passt_zum_wunsch(query, t.get("name", "")):
            punkte += 2
        if _passt_zum_wunsch(query, *(a.get("name", "") for a in t.get("artists", []))):
            punkte += 1
        if punkte > beste_punkte:
            bester, beste_punkte = t, punkte
    return bester


class SpotifyAccount:
    def __init__(self, account: str) -> None:
        self.account = account
        self._refresh_token = self._load_refresh_token()
        self._access_token: str | None = None
        self._expires_at = 0.0

    @property
    def _token_path(self) -> Path:
        return REPO / f"token_{self.account}.json"

    def _load_refresh_token(self) -> str:
        if not self._token_path.exists():
            raise FileNotFoundError(
                f"{self._token_path} fehlt. Erst: python scripts/spotify_auth.py "
                f"--account {self.account}"
            )
        return json.loads(self._token_path.read_text())["refresh_token"]

    def _persist_refresh_token(self, new_token: str) -> None:
        """PKCE-Flow rotiert Refresh-Tokens — neues Token auf Disk schreiben."""
        data = json.loads(self._token_path.read_text())
        if data.get("refresh_token") == new_token:
            return
        data["refresh_token"] = new_token
        tmp = self._token_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        tmp.chmod(0o600)  # Refresh-Token: nicht world-readable
        tmp.replace(self._token_path)
        log.debug("rotated refresh token persisted for %s", self.account)

    async def _access(self, client: httpx.AsyncClient) -> str:
        cached = self._access_token
        if cached and time.time() < self._expires_at - 30:
            return cached
        cid = os.environ["SPOTIFY_CLIENT_ID"]
        secret = os.environ["SPOTIFY_CLIENT_SECRET"]
        resp = await client.post(
            TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": self._refresh_token},
            auth=(cid, secret),
            timeout=15,
        )
        if resp.status_code >= 400:
            # Spotify legt den Grund in den Body ("invalid_grant" = Token
            # zurueckgezogen/abgelaufen). Ohne diese Zeile stand im Journal
            # nur ein nacktes "400 Bad Request" ohne Konto und ohne Grund.
            try:
                body = resp.json()
                grund = body.get("error_description") or body.get("error") or resp.text
            except ValueError:
                grund = resp.text
            log.error(
                "Spotify-Token-Refresh für '%s' fehlgeschlagen (HTTP %d): %s",
                self.account,
                resp.status_code,
                grund,
            )
            if resp.status_code in (400, 401):
                raise SpotifyAuthError(self.account, str(grund))
            resp.raise_for_status()
        tok = resp.json()
        access: str = tok["access_token"]
        self._access_token = access
        self._expires_at = time.time() + int(tok.get("expires_in", 3600))
        new_refresh = tok.get("refresh_token")
        if new_refresh and new_refresh != self._refresh_token:
            self._refresh_token = new_refresh
            self._persist_refresh_token(new_refresh)
        log.debug("access token refreshed for %s", self.account)
        return access

    async def _headers(self, client: httpx.AsyncClient) -> dict:
        return {"Authorization": f"Bearer {await self._access(client)}"}

    async def find_device(self, client: httpx.AsyncClient, name: str = EVOKE_NAME) -> str | None:
        r = await client.get(
            f"{API}/me/player/devices", headers=await self._headers(client), timeout=15
        )
        r.raise_for_status()
        devices = r.json().get("devices", [])
        if name == MAC_BY_TYPE:
            treffer = [d for d in devices if str(d.get("type", "")).lower() == "computer"]
            if len(treffer) > 1:
                namen = [d["name"] for d in treffer]
                log.warning("[%s] several computers, none chosen: %s", self.account, namen)
                raise SpotifyMacUnklar(namen)
        else:
            # An empty configured name matches nothing, not the first device.
            treffer = [d for d in devices if name and name.lower() in d["name"].lower()]
        if treffer:
            return treffer[0]["id"]
        # Je Konto stehen nur die Geräte in der Liste, die es zuletzt selbst
        # angesprochen hat (gemessen 16.09.2026, telefon-ai#60).
        log.warning(
            "[%s] device '%s' not found. Gerät an, im WLAN, von diesem Konto zuletzt benutzt?",
            self.account,
            name,
        )
        return None

    async def find_playlist(self, client: httpx.AsyncClient, query: str) -> str | None:
        # Spotify liefert hoechstens 50 pro Seite. Ohne Blaettern war ab der
        # 51. Playlist einfach nichts mehr auffindbar, ohne jede Fehlermeldung.
        url: str | None = f"{API}/me/playlists"
        params: dict | None = {"limit": 50}
        while url:
            r = await client.get(
                url, headers=await self._headers(client), params=params, timeout=15
            )
            r.raise_for_status()
            data = r.json()
            for pl in data.get("items", []):
                if query.lower() in pl["name"].lower():
                    return pl["uri"]
            url = data.get("next")
            params = None  # 'next' bringt die Parameter schon mit
        return None

    async def play_playlist(
        self,
        client: httpx.AsyncClient,
        playlist_uri: str,
        device_name: str = EVOKE_NAME,
    ) -> bool:
        return await self.play_context(client, playlist_uri, device_name)

    @records_playback
    async def play_context(
        self,
        client: httpx.AsyncClient,
        context_uri: str,
        device_name: str = EVOKE_NAME,
    ) -> bool:
        """Beliebigen Spotify-Kontext starten (playlist/artist/album).

        Gibt True zurück, wenn /me/player danach diesen Kontext zeigt. False
        nur, wenn das Gerät fehlt (auch bei 404 auf den PUT). Wirft
        SpotifyPlayFailed, wenn der PUT sonst abgelehnt wird, und SpotifyPlayRejected, wenn Spotify 204 sagt, aber
        nichts passiert ist.
        """
        device_id = await self.find_device(client, device_name)
        if device_id is None:
            return False
        r = await client.put(
            f"{API}/me/player/play",
            headers=await self._headers(client),
            params={"device_id": device_id},
            json={"context_uri": context_uri},
            timeout=15,
        )
        if r.status_code not in (200, 202, 204):
            log.error("play failed: %s %s", r.status_code, r.text)
            if r.status_code == 404:
                return False  # the device is gone, same answer as not found
            raise SpotifyPlayFailed(r.status_code)
        await self._verify_playback(
            client, context_uri=context_uri, device_name=device_name, device_id=device_id
        )
        log.info("[%s] playing %s on %s", self.account, context_uri, device_name)
        return True

    async def _verify_playback(
        self,
        client: httpx.AsyncClient,
        context_uri: str | None = None,
        uris: list[str] | None = None,
        device_name: str = EVOKE_NAME,
        device_id: str | None = None,
    ) -> None:
        """Nach dem PUT nachmessen, was der Player wirklich spielt.

        Regel "LLM urteilt, Code rechnet": Erfolg kommt aus /me/player, nicht
        aus dem Statuscode. Spotify quittiert auch einen toten Kontext mit
        204 (telefon-ai#66). Kurz warten, dann bis zu VERIFY_ATTEMPTS Mal
        lesen — der Player meldet den neuen Kontext nicht immer sofort.

        Right content on a device other than `device_id` is still a success for
        now: keep reading, and warn if it stays that way (#127).
        """
        gesehen: str | None = None
        anderes_geraet: dict | None = None
        for _ in range(VERIFY_ATTEMPTS):
            await asyncio.sleep(VERIFY_WAIT)
            try:
                r = await client.get(
                    f"{API}/me/player", headers=await self._headers(client), timeout=15
                )
                if r.status_code == 204:
                    gesehen = None  # kein aktiver Player
                    continue
                r.raise_for_status()
                data = r.json()
            except (httpx.HTTPError, ValueError, SpotifyAuthError):
                if anderes_geraet is None:
                    raise
                break  # the content was already confirmed, do not turn that into a failure
            ctx = (data.get("context") or {}).get("uri")
            item = (data.get("item") or {}).get("uri")
            if (context_uri is not None and ctx == context_uri) or (
                uris is not None and item in uris
            ):
                geraet = data.get("device") or {}
                if device_id is None or geraet.get("id") in (None, device_id):
                    return
                anderes_geraet = geraet
                continue
            gesehen = f"context={ctx} item={item}"
        if anderes_geraet is not None:
            log.warning(
                "[%s] anderes Gerät: Soll %s (%s), /me/player meldet %s (%s)",
                self.account,
                device_name,
                device_id,
                anderes_geraet.get("name"),
                anderes_geraet.get("id"),
            )
            return
        gewollt = context_uri or uris
        log.error(
            "[%s] Spotify hat %s nicht angenommen, /me/player zeigt %s",
            self.account,
            gewollt,
            gesehen,
        )
        raise SpotifyPlayRejected(
            context_uri or (uris or [""])[0], gesehen, geraet=_geraet_key(device_name)
        )

    async def currently_playing(self, client: httpx.AsyncClient) -> dict | None:
        """Aktuell spielenden Track zurückgeben oder None wenn nichts läuft."""
        r = await client.get(
            f"{API}/me/player/currently-playing",
            headers=await self._headers(client),
            timeout=15,
        )
        if r.status_code == 204:
            return None
        r.raise_for_status()
        data = r.json()
        item = data.get("item")
        if not item:
            return None
        return {
            "title": item.get("name"),
            "artists": [a.get("name") for a in item.get("artists", [])],
            "album": (item.get("album") or {}).get("name"),
            "is_playing": data.get("is_playing", False),
        }

    async def pause(self, client: httpx.AsyncClient) -> bool:
        """Wiedergabe dieses Kontos anhalten und nachmessen.

        True, wenn der Player danach steht. Wie beim Starten zählt nicht der
        Statuscode, sondern was /me/player/currently-playing danach meldet.
        Ein Fehler beim PUT (z. B. 403, 404) wird als httpx.HTTPStatusError
        weitergereicht.
        """
        r = await client.put(
            f"{API}/me/player/pause", headers=await self._headers(client), timeout=15
        )
        if r.status_code >= 400:
            log.error("[%s] pause failed: %s %s", self.account, r.status_code, r.text)
            r.raise_for_status()
        for _ in range(VERIFY_ATTEMPTS):
            await asyncio.sleep(VERIFY_WAIT)
            info = await self.currently_playing(client)
            if info is None or not info.get("is_playing"):
                log.info("[%s] paused", self.account)
                return True
        log.error("[%s] Spotify hat die Pause nicht angenommen, Player spielt weiter", self.account)
        return False

    @records_playback
    async def play_uris(
        self,
        client: httpx.AsyncClient,
        uris: list[str],
        device_name: str = EVOKE_NAME,
    ) -> bool:
        """Einzelne Titel starten.

        Ein Track ist kein Kontext — mit context_uri antwortet Spotify 400.
        Dafür gibt es das Feld 'uris'.
        """
        device_id = await self.find_device(client, device_name)
        if device_id is None:
            return False
        r = await client.put(
            f"{API}/me/player/play",
            headers=await self._headers(client),
            params={"device_id": device_id},
            json={"uris": uris},
            timeout=15,
        )
        if r.status_code not in (200, 202, 204):
            log.error("play failed: %s %s", r.status_code, r.text)
            if r.status_code == 404:
                return False  # the device is gone, same answer as not found
            raise SpotifyPlayFailed(r.status_code)
        await self._verify_playback(client, uris=uris, device_name=device_name, device_id=device_id)
        log.info("[%s] playing %s on %s", self.account, uris, device_name)
        return True

    async def search_tracks(self, client: httpx.AsyncClient, query: str) -> list[dict]:
        """Spotify's candidates for a track search, in Spotify's order."""
        r = await client.get(
            f"{API}/search",
            headers=await self._headers(client),
            params={"q": query, "type": "track", "limit": TRACK_KANDIDATEN},
            timeout=15,
        )
        r.raise_for_status()
        return r.json().get("tracks", {}).get("items", [])

    async def find_track(self, client: httpx.AsyncClient, query: str) -> dict | None:
        """Einzelnen Titel suchen. Gibt uri, name, artists und vorlesbare Bezeichnung zurück."""
        items = await self.search_tracks(client, query)
        if not items:
            return None
        t = _beste_wahl(query, items)
        artist_names = [a["name"] for a in t.get("artists", [])]
        artists = ", ".join(artist_names)
        return {
            "uri": t["uri"],
            "name": t["name"],
            "artists": artist_names,
            "label": f"'{t['name']}' von {artists}" if artists else f"'{t['name']}'",
        }

    async def find_artist(self, client: httpx.AsyncClient, query: str) -> dict | None:
        """Künstler suchen. Gibt uri und name zurück — der Name ist für die
        Ähnlichkeitsprüfung nötig, Spotify liefert zu fast allem irgendwen."""
        r = await client.get(
            f"{API}/search",
            headers=await self._headers(client),
            params={"q": query, "type": "artist", "limit": 1},
            timeout=15,
        )
        r.raise_for_status()
        items = r.json().get("artists", {}).get("items", [])
        if not items:
            return None
        return {"uri": items[0]["uri"], "name": items[0]["name"]}


_accounts: dict[str, SpotifyAccount] = {}


def _get_account(name: str) -> SpotifyAccount:
    if name not in _accounts:
        _accounts[name] = SpotifyAccount(name)
    return _accounts[name]


def _match_account_name(spoken: str) -> str | None:
    if not spoken:
        return None
    s = spoken.strip().lower()
    for name in KNOWN_ACCOUNTS:
        if s == name.lower() or s in name.lower() or name.lower() in s:
            return name
    return None


async def handle_spotify_now_playing(args: dict) -> dict:
    """Was läuft gerade? Fragt jedes eingerichtete Konto und liefert das
    erste 'is_playing=true', sonst den ersten gefundenen Track."""
    wer = (args.get("wer") or "").strip()
    matched = _match_account_name(wer)
    candidates = [matched] if matched else KNOWN_ACCOUNTS
    fallback: tuple[str, dict] | None = None
    abgemeldet: list[str] = []
    async with httpx.AsyncClient() as client:
        for name in candidates:
            try:
                acct = _get_account(name)
            except FileNotFoundError:
                continue
            try:
                info = await acct.currently_playing(client)
            except SpotifyAuthError:
                abgemeldet.append(name)
                continue
            except httpx.HTTPError as exc:
                log.warning("currently-playing failed for %s: %s", name, exc)
                continue
            if info is None:
                continue
            if info.get("is_playing"):
                return _format_now_playing(info)
            if fallback is None:
                fallback = (name, info)
    if fallback is not None:
        return _format_now_playing(fallback[1], playing=False)
    if abgemeldet:
        wessen = " und ".join(n.capitalize() for n in abgemeldet)
        return {
            "ok": False,
            "ack": (
                f"Die Spotify-Anmeldung für {wessen} ist abgelaufen — ich kann "
                f"gerade nicht nachsehen."
            ),
        }
    return {"ok": False, "ack": "Gerade läuft nichts."}


# Läuft auf Spotify nichts, kann die Musik im Raum trotzdem laufen, etwa vom
# Radio. Dann darf das Modell nicht "ist aus" sagen (#28).
NICHTS_ZU_PAUSIEREN_HINWEIS = (
    "Auf Spotify läuft nichts, angehalten wurde nichts. Sag das so und "
    "behaupte nicht, du hättest die Musik ausgemacht."
)


async def handle_spotify_pause(args: dict) -> dict:
    """Musik anhalten (#28).

    Fragt jedes eingerichtete Konto wie handle_spotify_now_playing und hält
    jedes an, auf dem gerade etwas läuft. Wer anruft, spielt keine Rolle:
    angehalten wird die Musik, die im Raum läuft, egal über wessen Konto.
    """
    angehalten: list[str] = []
    abgelehnt: list[str] = []
    abgemeldet: list[str] = []
    fehler: list[str] = []
    async with httpx.AsyncClient() as client:
        for name in KNOWN_ACCOUNTS:
            try:
                acct = _get_account(name)
            except FileNotFoundError:
                continue
            try:
                info = await acct.currently_playing(client)
                if info is None or not info.get("is_playing"):
                    continue
                if await acct.pause(client):
                    angehalten.append(name)
                else:
                    abgelehnt.append(name)
            except SpotifyAuthError:
                abgemeldet.append(name)
            except httpx.HTTPError as exc:
                log.warning("spotify_pause failed for %s: %s", name, exc)
                fehler.append(f"{name}: {exc}")
    if angehalten and not abgelehnt:
        ergebnis: dict = {"ok": True, "ack": "Die Musik ist aus."}
        if fehler:
            ergebnis["error"] = "; ".join(fehler)
        return ergebnis
    if abgelehnt:
        return {"ok": False, "ack": "Spotify hat die Pause nicht angenommen, die Musik läuft noch."}
    if fehler:
        return {
            "ok": False,
            "ack": "Spotify antwortet gerade nicht, ich konnte die Musik nicht anhalten.",
            "error": "; ".join(fehler),
        }
    if abgemeldet:
        wessen = " und ".join(n.capitalize() for n in abgemeldet)
        return {
            "ok": False,
            "ack": (
                f"Die Spotify-Anmeldung für {wessen} ist abgelaufen, ich kann die "
                f"Musik nicht anhalten."
            ),
        }
    return {
        "ok": False,
        "ack": "Auf Spotify läuft gerade nichts.",
        "hinweis": NICHTS_ZU_PAUSIEREN_HINWEIS,
    }


def _format_now_playing(info: dict, playing: bool = True) -> dict:
    title = info.get("title") or "ein Stück"
    artists = info.get("artists") or []
    artist_str = " und ".join(artists) if artists else "unbekannter Künstler"
    verb = "läuft gerade" if playing else "war zuletzt"
    return {
        "ok": True,
        "ack": f"Das {verb}: '{title}' von {artist_str}.",
        "title": title,
        "artists": artists,
    }


async def _play_artist(query: str, wer: str, geraet: str = STANDARD_GERAET) -> dict:
    """Künstler suchen + Top-Tracks starten. Konto egal für die Suche,
    aber für den Playback brauchen wir ein eingerichtetes Konto."""
    matched = _match_account_name(wer)
    candidates = [matched] if matched else KNOWN_ACCOUNTS
    abgemeldet: list[str] = []
    async with httpx.AsyncClient() as client:
        for name in candidates:
            try:
                acct = _get_account(name)
            except FileNotFoundError:
                continue
            try:
                treffer = await acct.find_artist(client, query)
            except SpotifyAuthError as exc:
                # Ohne Namensnennung laufen wir ueber alle Konten — ein totes
                # ueberspringen, statt hier abzubrechen.
                if not matched:
                    abgemeldet.append(name)
                    continue
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except httpx.HTTPError as exc:
                return _keine_antwort(exc)
            if treffer is None:
                return _nichts_gefunden(f"Ich finde keinen Künstler '{query}'.")
            if not _passt_zum_wunsch(query, treffer["name"]):
                log.info("artist search '%s' returned '%s' — nicht ähnlich genug", query, treffer)
                return {
                    "ok": False,
                    "ack": (
                        f"Zu '{query}' finde ich nur den Künstler '{treffer['name']}' — "
                        f"meintest du den?"
                    ),
                }
            try:
                ok = await acct.play_context(client, treffer["uri"], device_name=GERAETE[geraet])
            except SpotifyAuthError as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayRejected as exc:
                return _abgelehnt(exc)
            except SpotifyPlayFailed as exc:
                return _abgelehnt(exc)
            except httpx.HTTPError as exc:
                return _keine_antwort(exc)
            if ok:
                wer_ack = f" für {name.capitalize()}" if matched else ""
                return {
                    "ok": True,
                    "ack": f"Spiele {treffer['name']}{wer_ack} {_auf_dem(geraet)}.",
                }
            return _nicht_erreichbar(geraet, name)
    if abgemeldet:
        wessen = " und ".join(n.capitalize() for n in abgemeldet)
        return {
            "ok": False,
            "ack": (
                f"Die Spotify-Anmeldung für {wessen} ist abgelaufen und muss am "
                f"Rechner neu eingerichtet werden."
            ),
        }
    return {"ok": False, "ack": "Kein Konto eingerichtet."}


async def _play_track(query: str, wer: str, geraet: str = STANDARD_GERAET) -> dict:
    """Einzelnen Titel suchen und starten.

    Die Suche laeuft ueber Spotifys Katalog, ist also kontounabhaengig — das
    Konto braucht es nur fuers Abspielen. Deshalb reicht ein funktionierendes
    Konto, auch wenn das andere abgemeldet ist.
    """
    matched = _match_account_name(wer)
    candidates = [matched] if matched else KNOWN_ACCOUNTS
    abgemeldet: list[str] = []
    async with httpx.AsyncClient() as client:
        for name in candidates:
            try:
                acct = _get_account(name)
            except FileNotFoundError:
                continue
            try:
                treffer = await acct.find_track(client, query)
            except SpotifyAuthError as exc:
                if not matched:
                    abgemeldet.append(name)
                    continue
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except httpx.HTTPError as exc:
                return _keine_antwort(exc)
            if treffer is None:
                return _nichts_gefunden(f"Ich finde kein Stück '{query}'.")
            # Spotify liefert zu fast allem einen ersten Song. Ohne diese
            # Pruefung lief zu "Evoke Play" der Titel "That Two Can Play".
            kandidaten = [treffer.get("name") or treffer.get("label", "")]
            kandidaten += treffer.get("artists", [])
            if not _passt_zum_wunsch(query, *kandidaten):
                log.info("track search '%s' returned %s — nicht ähnlich genug", query, treffer)
                return {
                    "ok": False,
                    "ack": f"Zu '{query}' finde ich nur {treffer['label']} — meintest du das?",
                }
            try:
                ok = await acct.play_uris(client, [treffer["uri"]], device_name=GERAETE[geraet])
            except SpotifyAuthError as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayRejected as exc:
                return _abgelehnt(exc)
            except SpotifyPlayFailed as exc:
                return _abgelehnt(exc)
            except httpx.HTTPError as exc:
                return _keine_antwort(exc)
            if ok:
                return {"ok": True, "ack": f"Ich spiele {treffer['label']} {_auf_dem(geraet)}."}
            return _nicht_erreichbar(geraet, name)
    if abgemeldet:
        wessen = " und ".join(n.capitalize() for n in abgemeldet)
        return {
            "ok": False,
            "ack": (
                f"Die Spotify-Anmeldung für {wessen} ist abgelaufen und muss am "
                f"Rechner neu eingerichtet werden."
            ),
        }
    return {"ok": False, "ack": "Kein Konto eingerichtet."}


def _mix_wuensche(
    roh: object, geraet: str = STANDARD_GERAET
) -> tuple[list[tuple[str, str]], list[str]]:
    """The model's `titel` list as (title, artist) pairs, plus what was dropped.

    Dropped are unusable entries and the titles beyond MIX_MAX_TITEL.
    """
    if not isinstance(roh, list):
        if roh is not None:
            log.warning("mix: 'titel' ist keine Liste: %.80r", roh)
        return [], []
    wuensche: list[tuple[str, str]] = []
    kaputt: list[str] = []
    for eintrag in roh:
        werte = []
        if isinstance(eintrag, dict):
            for feld in ("titel", "kuenstler"):
                wert = eintrag.get(feld)
                if isinstance(wert, str):
                    werte.append(_ohne_geraetenamen(wert, geraet))
        if len(werte) == 2 and all(werte):
            wuensche.append((werte[0], werte[1]))
        else:
            log.warning("mix: unbrauchbarer Eintrag übersprungen: %.80r", eintrag)
            kaputt.append(f"unbrauchbarer Eintrag: {eintrag!r}"[:80])
    if len(wuensche) > MIX_MAX_TITEL:
        log.warning(
            "mix: %d Titel, gekürzt auf %d, weggelassen: %s",
            len(wuensche),
            MIX_MAX_TITEL,
            wuensche[MIX_MAX_TITEL:],
        )
        kaputt += [f"'{t}' von {k}" for t, k in wuensche[MIX_MAX_TITEL:]]
    return wuensche[:MIX_MAX_TITEL], kaputt


async def _suche_mix(
    client: httpx.AsyncClient, acct: SpotifyAccount, wuensche: list[tuple[str, str]]
) -> tuple[list[dict | None], int, list[str]]:
    """Search all wishes, at most MIX_PARALLEL at once, within MIX_SUCHFRIST_S.

    Returns one hit or None per wish (same order), the number of searches that
    Spotify answered, and the errors. After an HTTP 429 no further search
    starts; nothing waits or retries.
    """
    treffer: list[dict | None] = [None] * len(wuensche)
    fehler: list[str] = []
    beantwortet = 0
    gebremst = False
    plaetze = asyncio.Semaphore(MIX_PARALLEL)

    async def suche(i: int, titel: str, kuenstler: str) -> None:
        nonlocal beantwortet, gebremst
        async with plaetze:
            if gebremst:
                log.info("mix: '%s' von %s nicht mehr gesucht (429)", titel, kuenstler)
                return
            try:
                items = await acct.search_tracks(client, f"{titel} {kuenstler}")
                treffer[i] = _passender_treffer(titel, kuenstler, items)
            except (httpx.HTTPError, SpotifyAuthError, ValueError) as exc:
                if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
                    gebremst = True
                    log.warning(
                        "mix: Spotify bremst (429, Retry-After %s), keine weiteren Suchen",
                        exc.response.headers.get("retry-after"),
                    )
                log.warning("mix: Suche nach '%s' von %s: %s", titel, kuenstler, exc)
                fehler.append(str(exc))
                return
            beantwortet += 1
            if treffer[i] is None:
                log.info("mix: '%s' von %s: kein passender Treffer", titel, kuenstler)

    aufgaben = [asyncio.create_task(suche(i, t, k)) for i, (t, k) in enumerate(wuensche)]
    try:
        fertig, offen = await asyncio.wait(aufgaben, timeout=MIX_SUCHFRIST_S)
    finally:
        for aufgabe in aufgaben:
            aufgabe.cancel()
    if offen:
        log.warning("mix: Suchfrist von %.1f s um, %d Suchen offen", MIX_SUCHFRIST_S, len(offen))
        await asyncio.wait(offen)
    for aufgabe in fertig:
        aufgabe.result()  # a programming error must not vanish
    return treffer, beantwortet, fehler


async def _play_mix(thema: str, roh: object, wer: str, geraet: str = STANDARD_GERAET) -> dict:
    """Search the model's titles and start all hits with one play call.

    No playlist is created and nothing is saved to the library (#116).
    """
    wuensche, kaputt = _mix_wuensche(roh, geraet)
    if not wuensche:
        return {
            "ok": False,
            "ack": (
                "Für einen Mix fehlen die Titel. Ruf spotify_play noch einmal mit kind='mix' "
                "auf und gib im Feld 'titel' etwa zwölf Einträge mit 'titel' und 'kuenstler' mit."
            ),
        }
    matched = _match_account_name(wer)
    candidates = [matched] if matched else KNOWN_ACCOUNTS
    abgemeldet: list[str] = []
    async with httpx.AsyncClient() as client:
        for name in candidates:
            try:
                acct = _get_account(name)
            except FileNotFoundError:
                continue
            try:
                # One token refresh before the parallel searches: PKCE rotates
                # the refresh token, four refreshes at once would collide.
                await acct._access(client)
            except SpotifyAuthError as exc:
                if not matched:
                    abgemeldet.append(name)
                    continue
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except httpx.HTTPError as exc:
                return {"ok": False, "ack": "Spotify antwortet gerade nicht.", "error": str(exc)}

            treffer, beantwortet, fehler = await _suche_mix(client, acct, wuensche)
            gefunden: dict[str, dict] = {}
            nicht_gefunden: list[str] = []
            for (titel, kuenstler), t in zip(wuensche, treffer, strict=True):
                if t is None:
                    nicht_gefunden.append(f"'{titel}' von {kuenstler}")
                elif t["uri"] in gefunden:
                    log.info("mix: '%s' von %s doppelt, nur einmal gespielt", titel, kuenstler)
                else:
                    gefunden[t["uri"]] = t
            nicht_gefunden += kaputt
            if nicht_gefunden:
                log.info("mix '%s': nicht dabei: %s", thema, "; ".join(nicht_gefunden))
            if not gefunden:
                if not beantwortet:
                    return {
                        "ok": False,
                        "ack": "Spotify antwortet gerade nicht.",
                        "error": fehler[0] if fehler else "Suchfrist überschritten",
                    }
                zu = f" zu '{thema}'" if thema else ""
                return {
                    "ok": False,
                    "ack": f"Ich finde keinen der Titel für den Mix{zu}.",
                    "hinweis": MIX_NICHTS_GEFUNDEN_HINWEIS,
                    "nicht_gefunden": nicht_gefunden,
                }
            try:
                ok = await acct.play_uris(client, list(gefunden), device_name=GERAETE[geraet])
            except SpotifyAuthError as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayRejected as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayFailed as exc:
                return _abgelehnt(exc)
            except httpx.HTTPError as exc:
                return {"ok": False, "ack": "Spotify antwortet gerade nicht.", "error": str(exc)}
            if not ok:
                return _nicht_erreichbar(geraet, name)
            erste = [
                f"'{t['name']}' von {', '.join(a['name'] for a in t.get('artists', []))}"
                for t in list(gefunden.values())[:3]
            ]
            zum_thema = f" zum Thema '{thema}'" if thema else ""
            return {
                "ok": True,
                "ack": (
                    f"Ich spiele einen Mix{zum_thema} {_auf_dem(geraet)}, {len(gefunden)} Titel, "
                    f"zuerst {', '.join(erste)}."
                ),
                "nicht_gefunden": nicht_gefunden,
            }
    if abgemeldet:
        wessen = " und ".join(n.capitalize() for n in abgemeldet)
        return {
            "ok": False,
            "ack": (
                f"Die Spotify-Anmeldung für {wessen} ist abgelaufen und muss am "
                f"Rechner neu eingerichtet werden."
            ),
        }
    return {"ok": False, "ack": "Kein Konto eingerichtet."}


@warns_before_expiry
async def handle_spotify_play(args: dict) -> dict:
    """Realtime-Tool-Handler. Gibt {ok, ack} zurück (ack = vorlesbarer Text)."""
    try:
        return await _spotify_play(args)
    except SpotifyMacUnklar as exc:
        # Raised by find_device below every kind and fallback; one place answers.
        return {"ok": False, "ack": exc.ack}


async def _spotify_play(args: dict) -> dict:
    roh = (args.get("playlist") or args.get("query") or "").strip()
    wer = (args.get("wer") or "").strip()
    kind = (args.get("kind") or "playlist").strip().lower()
    geraet = (args.get("geraet") or STANDARD_GERAET).strip().lower()

    # A mix lives off `titel`; its theme may be missing.
    if not roh and kind != "mix":
        return {"ok": False, "ack": "Was soll ich spielen?"}
    if geraet not in GERAETE:
        # Das Schema erlaubt nur evoke|anlage|mac. Alles andere ist ein Fehler
        # des Aufrufers — nicht stillschweigend auf den Evoke umbiegen.
        return {"ok": False, "ack": f"Ein Gerät '{geraet}' kenne ich nicht."}

    # "auf dem Evoke Play" ist der Lautsprecher, nicht der Name (telefon-ai#65).
    # Das Gerät kommt ausschließlich aus `geraet`, nie aus dem Suchbegriff.
    wanted = _ohne_geraetenamen(roh, geraet)
    # For a mix, `playlist` is only the theme for the announcement: it is never
    # searched, so the Daylist refusal below does not apply to it.
    if kind == "mix":
        return await _play_mix(wanted, args.get("titel"), wer, geraet)
    if not wanted:
        return {
            "ok": False,
            "ack": "Ich habe nur den Lautsprecher verstanden — was soll ich darauf spielen?",
        }
    if wanted != roh:
        log.info("spotify_play: Gerätename entfernt: %r -> %r", roh, wanted)

    # Daylist, Discover Weekly, Release Radar: fuer Drittanbieter seit Nov
    # 2024 unerreichbar — nicht suchen, nicht raten (telefon-ai#66).
    if any(name in wanted.lower() for name in ALGORITHMIC_PLAYLISTS):
        # "nur in der eigenen App, nicht auf dem Mac" would be wrong: the Mac
        # runs that app.
        wo_nicht = "übers Telefon" if geraet == "mac" else _auf_dem(geraet)
        return {
            "ok": False,
            "ack": (
                f"Die Playlist '{wanted}' kann Spotify nur in der eigenen App starten, "
                f"nicht {wo_nicht}. Soll ich stattdessen etwas anderes spielen?"
            ),
        }

    _shortcuts_einmal_pruefen()

    if kind == "artist":
        return await _play_artist(wanted, wer, geraet)
    if kind == "track":
        return await _play_track(wanted, wer, geraet)

    async with httpx.AsyncClient() as client:
        matched = _match_account_name(wer)
        if matched:
            try:
                acct = _get_account(matched)
            except FileNotFoundError as exc:
                return {
                    "ok": False,
                    "ack": f"Konto {matched} ist nicht eingerichtet.",
                    "error": str(exc),
                }
            uri = _shortcut_uri(matched, wanted)
            if uri is None:
                try:
                    uri = await acct.find_playlist(client, wanted)
                except SpotifyAuthError as exc:
                    return {"ok": False, "ack": exc.ack, "error": str(exc)}
                except httpx.HTTPError as exc:
                    return {
                        "ok": False,
                        "ack": "Spotify antwortet gerade nicht.",
                        "error": str(exc),
                    }
            if uri is None:
                # Auch hier: erst Stueck, dann Kuenstler, bevor wir aufgeben.
                # Fehlt dabei das Gerät oder lehnt Spotify das Abspielen ab,
                # ist weitersuchen sinnlos: dafür steht `grund`.
                for versuch in (_play_track, _play_artist):
                    fallback = await versuch(wanted, wer, geraet)
                    if fallback.get("ok") or fallback.get("grund"):
                        return fallback
                return _nichts_gefunden(f"{matched.capitalize()}, ich finde nichts zu '{wanted}'.")
            try:
                ok = await acct.play_playlist(client, uri, device_name=GERAETE[geraet])
            except SpotifyAuthError as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayRejected as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayFailed as exc:
                return _abgelehnt(exc)
            except httpx.HTTPError as exc:
                return {"ok": False, "ack": "Spotify antwortet gerade nicht.", "error": str(exc)}
            if ok:
                return {
                    "ok": True,
                    "ack": f"Spiele {wanted} für {matched.capitalize()} {_auf_dem(geraet)}.",
                }
            return _nicht_erreichbar(geraet, matched)

        # Stufe 3: Playlist in allen verfügbaren Konten suchen
        # (Shortcuts zuerst, dann /me/playlists)
        hits: list[tuple[str, str]] = []
        abgemeldet: list[str] = []
        durchsucht: list[str] = []
        for name in KNOWN_ACCOUNTS:
            try:
                acct = _get_account(name)
            except FileNotFoundError:
                continue
            uri = _shortcut_uri(name, wanted)
            if uri is None:
                try:
                    uri = await acct.find_playlist(client, wanted)
                except SpotifyAuthError:
                    # Ein totes Konto darf die Suche im anderen nicht abwuergen.
                    abgemeldet.append(name)
                    continue
                except httpx.HTTPError as exc:
                    log.warning("playlist lookup failed for %s: %s", name, exc)
                    continue
            durchsucht.append(name)
            if uri:
                hits.append((name, uri))

        if len(hits) == 1:
            name, uri = hits[0]
            try:
                ok = await _get_account(name).play_playlist(
                    client, uri, device_name=GERAETE[geraet]
                )
            except SpotifyAuthError as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayRejected as exc:
                return {"ok": False, "ack": exc.ack, "error": str(exc)}
            except SpotifyPlayFailed as exc:
                return _abgelehnt(exc)
            except httpx.HTTPError as exc:
                return {"ok": False, "ack": "Spotify antwortet gerade nicht.", "error": str(exc)}
            if ok:
                return {"ok": True, "ack": f"Spiele {wanted} {_auf_dem(geraet)}."}
            return _nicht_erreichbar(geraet, name)
        if len(hits) > 1:
            wessen = " oder ".join(n.capitalize() for n, _ in hits)
            return {
                "ok": False,
                "ack": (f"Die Playlist '{wanted}' gibt es bei {wessen}. Wessen soll ich nehmen?"),
            }
    # Keine Playlist dieses Namens. Der haeufigste Grund ist nicht ein
    # Tippfehler, sondern dass gar keine Playlist gemeint war: "spiel mir
    # ein schoenes Hamburger Lied" ist ein Stueck, kein Listenname. Das
    # Modell waehlt die Art erfahrungsgemaess falsch, also faellt der
    # Handler selbst zurueck, statt sich darauf zu verlassen.
    fallback = await _play_track(wanted, wer, geraet)
    if fallback.get("ok") or fallback.get("grund"):
        return fallback
    fallback = await _play_artist(wanted, wer, geraet)
    if fallback.get("ok") or fallback.get("grund"):
        return fallback

    # Die abgelaufene Anmeldung nur dann als Grund nennen, wenn wirklich
    # KEIN Konto durchsucht werden konnte. Vorher ueberschrieb diese
    # Meldung jeden erfolglosen Fund und liess Spotify dreimal
    # hintereinander kaputt aussehen, obwohl es dreimal etwas anderes war.
    if abgemeldet and not durchsucht:
        wessen = " und ".join(n.capitalize() for n in abgemeldet)
        return {
            "ok": False,
            "ack": (
                f"Die Spotify-Anmeldung für {wessen} ist abgelaufen und muss "
                f"am Rechner neu eingerichtet werden."
            ),
        }
    return _nichts_gefunden(f"Ich finde nichts zu '{wanted}'.")
