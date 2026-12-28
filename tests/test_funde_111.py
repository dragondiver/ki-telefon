"""Nachtraege zur Pruefung von #111."""

import asyncio
import json
import logging
import sqlite3

import httpx
import psycopg
import pytest
from test_funde_108 import GEHEIM, TOKEN, _Conn, _LangsameBridge, _puffer, _roh, _starte, _stati
from test_netz_audio import FakeBridge

import kitelefon.tasks as tasks_mod
from kitelefon.agents import recipes
from kitelefon.netz_audio import NetzAudioIO
from kitelefon.tasks import RemoteTaskQueue
from kitelefon.tools import handle_delegate_task


def _postgres(monkeypatch, ablehnen):
    angenommen: list = []
    monkeypatch.setattr(tasks_mod.psycopg, "connect", lambda *a, **k: _Conn(ablehnen, angenommen))
    return angenommen


@pytest.mark.parametrize(
    "fehler", [psycopg.DataError, psycopg.IntegrityError, psycopg.errors.ProgramLimitExceeded]
)
def test_abgelehnte_neue_aufgabe_wird_nicht_gepuffert(tmp_path, monkeypatch, caplog, fehler):
    _postgres(monkeypatch, {"kaputt": fehler})
    fallback = _puffer(tmp_path)

    ergebnis = handle_delegate_task(
        {"description": "kaputt", "deliver_via": "email"},
        RemoteTaskQueue("postgresql://x", fallback),
    )

    assert ergebnis["ok"] is False
    assert "nicht gespeichert" in ergebnis["error"]
    assert "anderen Worten" in ergebnis["error"]
    assert _stati(fallback) == []
    assert fehler.__name__ in caplog.text
    assert GEHEIM not in caplog.text


def test_program_limit_gibt_die_gepufferte_zeile_auf(tmp_path, monkeypatch):
    angenommen = _postgres(monkeypatch, {"riesig": psycopg.errors.ProgramLimitExceeded})
    fallback = _puffer(tmp_path, "riesig", "heil")

    RemoteTaskQueue("postgresql://x", fallback)._flush_fallback()

    assert angenommen == ["heil"]
    assert _stati(fallback) == ["failed", "synced"]


def test_kaputtes_payload_json_blockiert_nicht(tmp_path, monkeypatch):
    angenommen = _postgres(monkeypatch, {})
    fallback = _puffer(tmp_path, "kaputt", "heil")
    with sqlite3.connect(fallback._db_path) as conn:
        conn.execute("UPDATE tasks SET payload_json = '{' WHERE description = 'kaputt'")

    RemoteTaskQueue("postgresql://x", fallback)._flush_fallback()

    assert angenommen == ["heil"]
    assert _stati(fallback) == ["failed", "synced"]


@pytest.mark.parametrize(
    "fehler", [psycopg.ProgrammingError, psycopg.errors.UndefinedColumn, psycopg.InternalError]
)
def test_schemafehler_laesst_die_zeilen_liegen(tmp_path, monkeypatch, caplog, fehler):
    angenommen = _postgres(monkeypatch, {"a": fehler})
    fallback = _puffer(tmp_path, "a", "b")

    with caplog.at_level(logging.ERROR, logger="kitelefon.tasks"):
        RemoteTaskQueue("postgresql://x", fallback)._flush_fallback()

    assert angenommen == []
    assert _stati(fallback) == ["pending", "pending"]
    assert fehler.__name__ in caplog.text
    assert GEHEIM not in caplog.text


async def test_verleihfehler_nach_stop_ist_keiner():
    class Bridge(_LangsameBridge):
        async def __call__(self, url, headers):
            ws = await super().__call__(url, headers)
            if self.anzahl > 1:
                await ws.close()
                raise OSError("weg")
            return ws

    async with FakeBridge() as bridge:
        verbinden = Bridge()
        audio = NetzAudioIO(bridge.url, TOKEN, verbinden=verbinden)
        await audio.start_output()
        neu = asyncio.create_task(audio.neu_verbinden())
        await asyncio.wait_for(verbinden.wartet.wait(), 2)

        await audio.stop()
        verbinden.weiter.set()
        await asyncio.wait_for(neu, 2)

        assert not audio.verloren.is_set()
        assert not audio.verbunden


@pytest.mark.parametrize(
    ("roh", "gesendet", "ignoriert"), [("quick", "quick", None), (5, None, ["5"])]
)
async def test_filter_der_keine_liste_ist(monkeypatch, roh, gesendet, ignoriert):
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_URL", "https://example.test")
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_SECRET", "geheim")
    anfragen = []

    def handler(request):
        anfragen.append(request.url.params.get("filter"))
        return httpx.Response(200, json={"recipes": [], "total": 0})

    ergebnis = await recipes.handle_search_recipes(
        {"filter": roh}, transport=httpx.MockTransport(handler)
    )

    assert anfragen == [gesendet]
    assert ergebnis.get("ignorierte_filter") == ignoriert


@pytest.mark.parametrize("art", ["rueckruf", "werkzeuge"])
async def test_chunked_ist_411_und_nichts_laeuft(art):
    gelaufen: list = []
    srv, port, pfad = await _starte(art, gelaufen)
    koerper = json.dumps({"result": "x"}).encode()
    anfrage = (
        f"POST {pfad} HTTP/1.1\r\nX-Agent-Token: {TOKEN}\r\nTransfer-Encoding: chunked\r\n\r\n"
    ).encode() + b"%x\r\n%s\r\n0\r\n\r\n" % (len(koerper), koerper)
    try:
        assert (await _roh(port, anfrage))[0] == 411
        assert gelaufen == []
    finally:
        srv.close()
