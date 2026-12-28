"""spotify_play kind='mix': the model names the titles, the code searches and plays them (#116)."""

import asyncio
import json
import logging

import httpx
import pytest

from kitelefon import roles
from kitelefon.agents import spotify
from kitelefon.agents.spotify import (
    MIX_NICHTS_GEFUNDEN_HINWEIS,
    _passender_treffer,
    handle_spotify_play,
)
from kitelefon.tools import SPOTIFY_PLAY_TOOL_SCHEMA
from kitelefon.werkzeugdienst import start_server

_ECHTER_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def konten(monkeypatch, tmp_path):
    monkeypatch.setattr(spotify, "KNOWN_ACCOUNTS", ["otto", "paula"])
    monkeypatch.setattr(spotify, "_accounts", {})
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
    monkeypatch.setattr(spotify, "REPO", tmp_path)
    monkeypatch.setattr(spotify, "SHORTCUTS_PATH", tmp_path / "playlists.json")
    monkeypatch.setattr(spotify, "VERIFY_WAIT", 0.0)
    for name in ("otto", "paula"):
        (tmp_path / f"token_{name}.json").write_text(json.dumps({"refresh_token": name}))


def track(uri: str, name: str, *artists: str) -> dict:
    return {"uri": f"spotify:track:{uri}", "name": name, "artists": [{"name": a} for a in artists]}


class FakeSpotify:
    """Spotify behind a MockTransport. `katalog` maps a search query to candidates."""

    def __init__(self, katalog: dict | None = None) -> None:
        self.katalog = katalog or {}
        self.status: dict[str, int] = {}
        self.haengt: set[str] = set()
        self.abgemeldet: set[str] = set()
        self.geraete = [{"id": "d1", "name": "Evoke Play"}, {"id": "d2", "name": "Anlage"}]
        self.suchen: list[str] = []
        self.plays: list[tuple[str, list[str]]] = []
        self.token_anfragen = 0
        self.gleichzeitig = 0
        self.hoechstens = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        pfad = request.url.path
        if request.url.host == "accounts.spotify.com":
            self.token_anfragen += 1
            konto = dict(httpx.QueryParams(request.content.decode()))["refresh_token"]
            if konto in self.abgemeldet:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "tok"})
        if pfad == "/v1/search":
            q = request.url.params["q"]
            self.suchen.append(q)
            self.gleichzeitig += 1
            self.hoechstens = max(self.hoechstens, self.gleichzeitig)
            try:
                await asyncio.sleep(10 if q in self.haengt else 0.01)
            finally:
                self.gleichzeitig -= 1
            if q in self.status:
                return httpx.Response(self.status[q], headers={"Retry-After": "30"})
            return httpx.Response(200, json={"tracks": {"items": self.katalog.get(q, [])}})
        if pfad == "/v1/me/player/devices":
            return httpx.Response(200, json={"devices": self.geraete})
        if pfad == "/v1/me/player/play":
            uris = json.loads(request.content)["uris"]
            self.plays.append((request.url.params["device_id"], uris))
            return httpx.Response(204)
        if pfad == "/v1/me/player":
            return httpx.Response(200, json={"item": {"uri": self.plays[-1][1][0]}})
        raise AssertionError(f"unerwartet: {request.method} {pfad}")


@pytest.fixture
def fake(monkeypatch):
    f = FakeSpotify()
    monkeypatch.setattr(
        spotify.httpx,
        "AsyncClient",
        lambda *a, **kw: _ECHTER_CLIENT(transport=httpx.MockTransport(f)),
    )
    return f


def wunsch(n: int) -> dict:
    return {"titel": f"Stueck{n:02d}", "kuenstler": f"Band{n:02d}"}


def fuellen(fake: FakeSpotify, anzahl: int) -> list[dict]:
    for n in range(anzahl):
        w = wunsch(n)
        q = f"{w['titel']} {w['kuenstler']}"
        fake.katalog[q] = [track(f"t{n:02d}", w["titel"], w["kuenstler"])]
    return [wunsch(n) for n in range(anzahl)]


def uris(*nummern: int) -> list[str]:
    return [f"spotify:track:t{n:02d}" for n in nummern]


async def mix(titel, **mehr) -> dict:
    return await handle_spotify_play(
        {"playlist": "Clint Eastwood", "kind": "mix", "titel": titel, **mehr}
    )


async def test_ein_play_aufruf_mit_allen_treffern_in_reihenfolge(fake):
    ergebnis = await mix(fuellen(fake, 12))

    assert ergebnis["ok"] is True
    assert fake.plays == [("d1", uris(*range(12)))]
    assert "Clint Eastwood" in ergebnis["ack"] and "12 Titel" in ergebnis["ack"]
    assert "'Stueck00' von Band00, 'Stueck01' von Band01" in ergebnis["ack"]
    assert ergebnis["nicht_gefunden"] == []
    assert fake.hoechstens == 4
    assert fake.token_anfragen == 1


async def test_falscher_kuenstler_wird_verworfen_und_gemeldet(fake, caplog):
    caplog.set_level(logging.INFO)
    liste = fuellen(fake, 3)
    fake.katalog["Stueck01 Band01"] = [track("x", "Stueck01", "Coverkapelle")]

    ergebnis = await mix(liste)

    assert fake.plays == [("d1", uris(0, 2))]
    assert ergebnis["nicht_gefunden"] == ["'Stueck01' von Band01"]
    assert "Stueck01" in caplog.text


async def test_artikel_allein_ist_kein_passender_kuenstler(fake):
    fake.katalog["Paint It Black The Rolling Stones"] = [
        track("x", "Paint It Black", "The Beatles")
    ]

    ergebnis = await mix([{"titel": "Paint It Black", "kuenstler": "The Rolling Stones"}])

    assert ergebnis["ok"] is False
    assert fake.plays == []


async def test_richtiger_treffer_nicht_auf_platz_eins(fake):
    fake.katalog["Stueck00 Band00"] = [
        track("nur_kuenstler", "Etwas anderes", "Band00"),
        track("nur_titel", "Stueck00", "Coverkapelle"),
        track("t00", "Stueck00", "Band00"),
    ]

    await mix([wunsch(0)])

    assert fake.plays == [("d1", uris(0))]


async def test_suchfehler_bricht_nicht_ab(fake):
    liste = fuellen(fake, 3)
    fake.status["Stueck01 Band01"] = 500

    ergebnis = await mix(liste)

    assert ergebnis["ok"] is True
    assert fake.plays == [("d1", uris(0, 2))]
    assert ergebnis["nicht_gefunden"] == ["'Stueck01' von Band01"]


async def test_429_beendet_das_suchen_und_spielt_das_gefundene(fake, caplog):
    liste = fuellen(fake, 12)
    fake.status["Stueck04 Band04"] = 429

    ergebnis = await mix(liste)

    assert ergebnis["ok"] is True
    # The searches running next to the 429 may finish, no new one starts.
    assert len(fake.suchen) <= 8
    assert fake.suchen.count("Stueck04 Band04") == 1
    assert fake.plays[0][1][:4] == uris(0, 1, 2, 3)
    assert len(ergebnis["nicht_gefunden"]) == 12 - len(fake.plays[0][1])
    assert "429" in caplog.text


async def test_zeitgrenze_spielt_was_da_ist(fake, monkeypatch, caplog):
    monkeypatch.setattr(spotify, "MIX_SUCHFRIST_S", 0.3)
    liste = fuellen(fake, 3)
    fake.haengt.add("Stueck01 Band01")

    ergebnis = await asyncio.wait_for(mix(liste), 3)

    assert fake.plays == [("d1", uris(0, 2))]
    assert ergebnis["nicht_gefunden"] == ["'Stueck01' von Band01"]
    assert "Suchfrist" in caplog.text


async def test_kein_treffer(fake):
    ergebnis = await mix([wunsch(0), wunsch(1)])

    assert ergebnis["ok"] is False
    assert ergebnis["hinweis"] == MIX_NICHTS_GEFUNDEN_HINWEIS
    assert "noch einmal" in ergebnis["hinweis"] and "ehrlich" in ergebnis["hinweis"]
    assert len(ergebnis["nicht_gefunden"]) == 2
    assert fake.plays == []


async def test_alle_suchen_scheitern_ist_nicht_nichts_gefunden(fake):
    fake.status["Stueck00 Band00"] = 500

    ergebnis = await mix([wunsch(0)])

    assert ergebnis["ack"] == "Spotify antwortet gerade nicht."
    assert "hinweis" not in ergebnis


@pytest.mark.parametrize(
    "titel", [None, [], "Stueck00", [None, "x", {"titel": "a"}, {"titel": " ", "kuenstler": 3}]]
)
async def test_fehlende_oder_kaputte_liste(fake, titel):
    ergebnis = await mix(titel)

    assert ergebnis["ok"] is False
    assert "'titel'" in ergebnis["ack"] and "'kuenstler'" in ergebnis["ack"]
    assert fake.suchen == []


async def test_kaputte_eintraege_werden_uebersprungen(fake, caplog):
    liste = fuellen(fake, 1)

    ergebnis = await mix([42, *liste, {"titel": "ohne"}])

    assert fake.plays == [("d1", uris(0))]
    assert len(ergebnis["nicht_gefunden"]) == 2
    assert "unbrauchbarer Eintrag" in caplog.text


async def test_anlage_und_geraetename_nicht_im_suchbegriff(fake):
    liste = fuellen(fake, 1)
    liste[0]["titel"] += " auf der Anlage"

    ergebnis = await mix(liste, geraet="anlage", playlist="Western auf der Anlage")

    assert fake.suchen == ["Stueck00 Band00"]
    assert fake.plays == [("d2", uris(0))]
    assert "'Western' auf der Anlage" in ergebnis["ack"]


async def test_geraet_fehlt(fake):
    fake.geraete = []

    ergebnis = await mix(fuellen(fake, 1))

    assert ergebnis["ok"] is False and ergebnis["grund"] == "geraet"


async def test_daylist_im_thema_wird_nicht_abgelehnt(fake):
    ergebnis = await mix(fuellen(fake, 1), playlist="Musik wie auf meiner Daylist")

    assert ergebnis["ok"] is True
    assert len(fake.plays) == 1


async def test_abgelaufene_anmeldung_mit_wer(fake):
    fake.abgemeldet = {"otto"}

    ergebnis = await mix(fuellen(fake, 1), wer="Otto")

    assert ergebnis["ok"] is False
    assert "Anmeldung für Otto ist abgelaufen" in ergebnis["ack"]
    assert fake.suchen == []


async def test_abgelaufene_anmeldung_ohne_wer_nimmt_das_andere_konto(fake):
    fake.abgemeldet = {"otto"}

    ergebnis = await mix(fuellen(fake, 1))

    assert ergebnis["ok"] is True

    fake.abgemeldet = {"otto", "paula"}
    spotify._accounts.clear()
    ergebnis = await mix([wunsch(0)])

    assert "Otto und Paula ist abgelaufen" in ergebnis["ack"]


async def test_duplikate_nur_einmal(fake):
    liste = fuellen(fake, 2)

    await mix([liste[0], liste[1], liste[0]])

    assert fake.plays == [("d1", uris(0, 1))]


async def test_mehr_als_fuenfzehn_titel_werden_gekuerzt(fake, caplog):
    ergebnis = await mix(fuellen(fake, 18))

    assert ergebnis["nicht_gefunden"] == [f"'Stueck{n}' von Band{n}" for n in (15, 16, 17)]

    assert fake.plays == [("d1", uris(*range(15)))]
    assert len(fake.suchen) == 15
    assert "gekürzt auf 15" in caplog.text and "Stueck17" in caplog.text


async def test_schema_kommt_ueber_den_werkzeugdienst_an():
    async def ausfuehren(name, args):
        return {}

    srv = await start_server(ausfuehren, host="127.0.0.1", port=0, token="geheim")
    try:
        port = srv.sockets[0].getsockname()[1]
        async with _ECHTER_CLIENT() as client:
            r = await client.get(
                f"http://127.0.0.1:{port}/werkzeuge", headers={"X-Agent-Token": "geheim"}
            )
    finally:
        srv.close()
        await srv.wait_closed()
    schema = next(w for w in r.json()["werkzeuge"] if w["name"] == "spotify_play")
    eigenschaften = schema["parameters"]["properties"]
    assert "mix" in eigenschaften["kind"]["enum"]
    assert eigenschaften["titel"]["items"]["required"] == ["titel", "kuenstler"]
    assert schema["parameters"]["required"] == ["playlist"]


def test_beschreibung_und_prompt_schicken_vage_wuensche_in_den_mix():
    for text in (SPOTIFY_PLAY_TOOL_SCHEMA["description"], roles.SPOTIFY_SUFFIX):
        assert "'mix'" in text or "kind='mix'" in text
        assert "zu X passt" in text
        assert "einen konkreten Titel oder Künstler" not in text
        assert "einen passenden\n  Titel oder Künstler" not in text


@pytest.mark.parametrize(
    "titel, kuenstler, gefunden_titel, gefunden_kuenstler",
    [
        ("A Fistful of Dollars", "Ennio Morricone", "For a Few Dollars More", "Ennio Morricone"),
        ("The Good, the Bad and the Ugly", "Morricone", "The Good Life", "Morricone"),
        ("Main Theme from Unforgiven", "Lennie Niehaus", "Love Theme", "Lennie Niehaus"),
        ("Imperial March", "John Williams", "March of the Toreadors", "John Denver"),
        (
            "Imperial March",
            "London Symphony Orchestra",
            "Radetzky March",
            "Vienna Philharmonic Orchestra",
        ),
        ("Sweet Child O' Mine", "Guns N' Roses", "Sweet Caroline", "The Roses"),
        ("Hurt", "Johnny Cash", "Hurt", "Johnny Mathis"),
        # One field right, the other wrong.
        ("Imperial March", "John Williams", "Imperial March", "John Denver"),
        ("Paint It Black", "The Rolling Stones", "Paint It Black", "The Beatles"),
        (
            "Imperial March",
            "London Symphony Orchestra",
            "Imperial March",
            "Vienna Philharmonic Orchestra",
        ),
        ("Hurt", "Johnny Cash", "Hurt So Good", "Johnny Cash"),
        ("Go", "Moby", "Go Your Own Way", "Moby"),
        ("Hurt", "Johnny", "Hurt", "Johnny Cash"),
    ],
)
def test_falsches_paar_wird_verworfen(titel, kuenstler, gefunden_titel, gefunden_kuenstler):
    items = [track("x", gefunden_titel, gefunden_kuenstler)]

    assert _passender_treffer(titel, kuenstler, items) is None


@pytest.mark.parametrize(
    "titel, kuenstler, gefunden_titel, gefunden_kuenstler",
    [
        ("The Ecstasy of Gold", "Morricone", "The Ecstasy Of Gold", "Ennio Morricone"),
        ("Halo", "Beyonce", "Halo", "Beyoncé"),
        ("Schrei nach Liebe", "Die Aerzte", "Schrei nach Liebe", "Die Ärzte"),
        ("Ace of Spades", "Motorhead", "Ace of Spades", "Motörhead"),
        ("Go", "Moby", "Go - Remastered", "Moby"),
        ("If", "Bread", "If - Remastered", "Bread"),
        ("Maktoube", "Marzieh", "Maktoube - Remastered", "Marzieh"),
        ("Satisfaction", "Rolling Stones", "(I Can't Get No) Satisfaction", "The Rolling Stones"),
        ("I Can't Get No Satisfaction", "Stones", "(I Can't Get No) Satisfaction", "The Stones"),
        ("Imperial March", "John Williams", "Star Wars - The Imperial March", "John Williams"),
        ("Sweet Child O' Mine", "Guns N Roses", "Sweet Child O’ Mine", "Guns N' Roses"),
        ("T.N.T.", "AC/DC", "TNT", "AC/DC"),
        ("In the Mood", "Glenn Miller Orchestra", "In The Mood", "Glenn Miller"),
    ],
)
def test_richtiges_paar_wird_angenommen(titel, kuenstler, gefunden_titel, gefunden_kuenstler):
    items = [track("x", gefunden_titel, gefunden_kuenstler)]

    assert _passender_treffer(titel, kuenstler, items) == items[0]


@pytest.mark.parametrize(
    "kuenstler, falsch, richtig",
    [
        ("Johnny Cash", "Johnny Mathis", "Johnny Cash"),
        ("Johnny Cash", "Johnny Cash Tribute Band", "Johnny Cash"),
        ("John Williams", "John Mayer Tribute", "John Williams"),
    ],
)
def test_rangfolge_nimmt_den_passenderen_kuenstler(kuenstler, falsch, richtig):
    items = [track("x", "Hurt", falsch), track("y", "Hurt", richtig)]

    assert _passender_treffer("Hurt", kuenstler, items) == items[1]


def test_rangfolge_nimmt_den_genaueren_titel():
    items = [
        track("x", "Ecstasy of Gold Reprise", "Morricone"),
        track("y", "The Ecstasy of Gold", "Morricone"),
    ]

    assert _passender_treffer("Ecstasy of Gold", "Morricone", items) == items[1]


async def test_richtiger_kuenstler_falscher_titel_spielt_nicht(fake):
    fake.katalog["A Fistful of Dollars Ennio Morricone"] = [
        track("x", "For a Few Dollars More", "Ennio Morricone")
    ]

    ergebnis = await mix([{"titel": "A Fistful of Dollars", "kuenstler": "Ennio Morricone"}])

    assert ergebnis["ok"] is False
    assert fake.plays == []


@pytest.mark.parametrize("thema", [None, ""])
async def test_mix_ohne_thema_spielt(fake, thema):
    ergebnis = await mix(fuellen(fake, 2), playlist=thema)

    assert ergebnis["ok"] is True
    assert "Thema" not in ergebnis["ack"]
    assert fake.plays == [("d1", uris(0, 1))]


async def test_programmierfehler_in_der_suche_bleibt_laut(fake, monkeypatch):
    def kaputt(*args):
        raise RuntimeError("Fehler im Code")

    monkeypatch.setattr(spotify, "_passender_treffer", kaputt)

    with pytest.raises(RuntimeError):
        await mix(fuellen(fake, 1))


@pytest.mark.parametrize(
    "kuenstler, gefunden",
    [
        ("Daft Punk feat. Pharrell Williams", ["Daft Punk", "Pharrell Williams", "Nile Rodgers"]),
        ("Daft Punk ft. Pharrell Williams", ["Daft Punk", "Pharrell Williams", "Nile Rodgers"]),
        ("Jay-Z feat. Alicia Keys", ["JAY-Z", "Alicia Keys"]),
        ("Eminem featuring Dido", ["Eminem", "Dido"]),
        ("Major Lazer feat. DJ Snake and MØ", ["Major Lazer", "DJ Snake", "MØ"]),
        ("Daft Punk feat. Somebody Else", ["Daft Punk"]),
        ("Prince and the Revolution", ["Prince"]),
    ],
)
def test_hauptkuenstler_genuegt(kuenstler, gefunden):
    items = [track("x", "Lied", *gefunden)]

    assert _passender_treffer("Lied", kuenstler, items) == items[0]


@pytest.mark.parametrize(
    "kuenstler, gefunden",
    [
        ("Johnny Cash feat. June Carter", "Johnny Mathis"),
        ("John Williams featuring Somebody", "John Denver"),
        ("Derek and the Dominos", "Bo Derek"),
    ],
)
def test_falscher_hauptkuenstler_wird_verworfen(kuenstler, gefunden):
    assert _passender_treffer("Lied", kuenstler, [track("x", "Lied", gefunden)]) is None


@pytest.mark.parametrize(
    "titel, gefunden",
    [
        ("Symphony No. 5", "Symphony No. 9"),
        ("Symphony No. 5", "Symphony No. 9 - 2005 Remaster"),
        ("The Four Seasons - Spring", "The Four Seasons - Winter"),
        ("Peer Gynt Suite (Morning Mood)", "Peer Gynt Suite (In the Hall of the Mountain King)"),
    ],
)
def test_andere_nummer_oder_anderer_satz_wird_verworfen(titel, gefunden):
    assert _passender_treffer(titel, "Band", [track("x", gefunden, "Band")]) is None


@pytest.mark.parametrize(
    "titel, gefunden",
    [
        ("The Good, the Bad and the Ugly", "The Good, The Bad And The Ugly - 2004 Remaster"),
        ("Symphony No. 5", "Symphony No. 5 - 2012 Remaster"),
        ("Song 2", "Song 2 - 2012 Remaster"),
        ("Paint It Black - Remastered 2011", "Paint It Black"),
        ("Paint It Black - Remastered 2011", "Paint It Black - 2004 Remaster"),
        ("Paint It Black (Live)", "Paint It Black"),
        ("The Four Seasons - Spring", "The Four Seasons - Spring"),
        ("Get Lucky", "Get Lucky (feat. Pharrell Williams)"),
        ("Stan", "Stan feat. Dido"),
        ("Get Lucky (feat. Pharrell Williams)", "Get Lucky - Radio Edit"),
    ],
)
def test_zusaetze_die_nicht_stoeren(titel, gefunden):
    items = [track("x", gefunden, "Band")]

    assert _passender_treffer(titel, "Band", items) == items[0]


def test_gattungswoerter_allein_machen_keinen_kuenstler():
    items = [track("x", "Lied", "Vienna Chamber Orchestra")]

    assert _passender_treffer("Lied", "Berlin Chamber Orchestra", items) is None


# --- #124: classical titles, as Spotify returned them on 28.12.2026 ------


@pytest.mark.parametrize(
    "wish, found",
    [
        ("Symphony No. 5", "Beethoven: Symphony No. 5 in C Minor, Op. 67: I. Allegro con brio"),
        ("Piano Concerto No. 21", "Piano Concerto No. 21 in C Major, K. 467: II. Andante"),
        ("Klavierkonzert Nr. 21", "Klavierkonzert Nr. 21 C-Dur KV 467: II. Andante"),
        ("Klavierkonzert Nr. 21", "Klavierkonzert Nr. 21 - II. Adagio"),
        ("Klavierkonzert Nr. 21", "Klavierkonzert Nr. 21 in C-Dur, K. 467: II. Andante"),
        (
            "The Four Seasons - Spring",
            "The Four Seasons - Violin Concerto in E Major, Op. 8 No. 1, "
            'RV 269 "Spring": I. Allegro',
        ),
        ("Nocturne No. 2", "Nocturne No. 2 in E-Flat Major, Op. 9 No. 2"),
        ("Nocturne No. 2", "Nocturne in E-Flat Major, Op. 9 No. 2"),
        ("Cello Suite No. 1", "Bach: Cello Suite No. 1 in G Major, BWV 1007: 1. Prélude"),
        ("Piano Concerto No. 21 Andante", "Piano Concerto No. 21 in C Major, K. 467: II. Andante"),
        ("Piano Concerto K. 467", "Piano Concerto No. 21 in C Major, K. 467: II. Andante"),
        ("Air", "J.S. Bach: Air, BWV 1068"),
    ],
)
def test_classical_title_is_accepted(wish, found):
    items = [track("x", found, "Band")]

    assert _passender_treffer(wish, "Band", items) == items[0]


@pytest.mark.parametrize(
    "wish, found",
    [
        ("Symphony No. 5", "Beethoven: Symphony No. 9 in D Minor, Op. 125: I. Allegro"),
        # A 5 in the catalogue or movement number is not "No. 5".
        ("Symphony No. 5", "Symphony No. 9 in D Minor, Op. 5"),
        ("Symphony No. 5", "Symphony No. 9 in D Minor, K. 5: V. Presto"),
        ("Symphony No. 5", "Dvořák: Symphony No. 9 in E Minor, Op. 95 No. 5: 5. Largo"),
        ("Symphony No. 5 in D Minor", "Symphony No. 5 in C Minor, Op. 67"),
        ("Symphony No. 5: II. Andante", "Symphony No. 5 in C Minor, Op. 67: I. Allegro"),
        ("Piano Concerto No. 21 Andante", "Piano Concerto No. 21 in C Major, K. 467: I. Allegro"),
        ("Piano Concerto K. 466", "Piano Concerto No. 21 in C Major, K. 467: II. Andante"),
        ("The Four Seasons - Winter", 'The Four Seasons - Concerto, RV 269 "Spring": I. Allegro'),
        ("Impossible", "Great Big Mission: Impossible"),
    ],
)
def test_other_classical_work_is_rejected(wish, found):
    assert _passender_treffer(wish, "Band", [track("x", found, "Band")]) is None


@pytest.mark.parametrize("key", ["", " in G Major, Op. 46"])
@pytest.mark.parametrize(
    "wish, work, movement",
    [
        ("Cello Suite No. 1 Prelude", "Cello Suite No. 1", "4. Sarabande"),
        ("Cello Suite No. 1 Prelude", "Cello Suite No. 1", "6. Gigue"),
        ("Symphony No. 5 Adagietto", "Symphony No. 5", "I. Trauermarsch"),
        ("Symphony No. 5 II.", "Symphony No. 5", "III. Allegro"),
        ("Symphony No. 5 2. Satz", "Symphony No. 5", "III. Allegro"),
        (
            "Peer Gynt Suite No. 1 Morning Mood",
            "Peer Gynt Suite No. 1",
            "IV. In the Hall of the Mountain King",
        ),
    ],
)
def test_other_movement_of_the_work_is_rejected(wish, work, movement, key):
    items = [track("x", f"{work}{key}: {movement}", "Band")]

    assert _passender_treffer(wish, "Band", items) is None


@pytest.mark.parametrize("key", ["", " in C Minor, Op. 67"])
def test_wish_for_the_work_takes_any_movement(key):
    items = [track("x", f"Symphony No. 5{key}: III. Allegro", "Band")]

    assert _passender_treffer("Symphony No. 5", "Band", items) == items[0]
