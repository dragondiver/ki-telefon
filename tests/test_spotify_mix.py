"""spotify_play kind='mix': das Modell nennt die Titel, der Code sucht und spielt sie (#116)."""

import asyncio
import json
import logging

import httpx
import pytest

from kitelefon import roles
from kitelefon.agents import spotify
from kitelefon.agents.spotify import NICHTS_GEFUNDEN_HINWEIS, handle_spotify_play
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
    """Spotify hinter einem MockTransport. `katalog`: Suchbegriff -> Kandidaten."""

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
    # Die neben dem 429 laufenden Suchen duerfen zu Ende gehen, neue beginnen nicht.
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
    assert ergebnis["hinweis"] == NICHTS_GEFUNDEN_HINWEIS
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
    await mix(fuellen(fake, 18))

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
