"""Funde aus dem Wochenreview vom 28.12.2026 (#108) und #110."""

import asyncio
import json
import logging
import sqlite3
from types import SimpleNamespace

import httpx
import psycopg
import pytest
from test_netz_audio import TOKEN, FakeBridge
from test_realtime import FakeTransport

from kitelefon import netz_audio, rueckruf, sprachkurs_call, werkzeugdienst
from kitelefon import tasks as tasks_mod
from kitelefon.agents import erinnerung, recipes
from kitelefon.memory import MAX_FAKTEN
from kitelefon.netz_audio import NetzAudioIO, VerleihFehler
from kitelefon.realtime import RealtimeSession, SessionState
from kitelefon.roles import ROLES
from kitelefon.tasks import RemoteTaskQueue, TaskQueue
from kitelefon.tools import handle_delegate_task, handle_zustellung_aendern

GEHEIM = "Sitzheizung-4711"


# --- 1: Antwort auf `verleihen` ----------------------------------------------


@pytest.mark.parametrize("antwort", ["[1]", "42", "null", '"verliehen"'])
async def test_antwort_ohne_objekt_ist_ein_verleihfehler(antwort):
    class WS:
        geschlossen = False

        async def send(self, daten):
            pass

        async def recv(self):
            return antwort

        async def close(self):
            self.geschlossen = True

    ws = WS()

    async def verbinden(url, headers):
        return ws

    with pytest.raises(VerleihFehler):
        await NetzAudioIO("ws://x", TOKEN, verbinden=verbinden).start_output()
    assert ws.geschlossen


# --- 2, 3, 4: Aufgaben-Puffer ------------------------------------------------


class _Conn:
    """psycopg.connect()-Ersatz: lehnt Beschreibungen nach Vorgabe ab."""

    def __init__(self, ablehnen, angenommen):
        self.ablehnen, self.angenommen = ablehnen, angenommen

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        fehler = self.ablehnen.get(params[2])
        if fehler:
            raise fehler(GEHEIM)
        self.angenommen.append(params[2])
        return SimpleNamespace(fetchone=lambda: (100,))

    def commit(self):
        pass


def _puffer(tmp_path, *beschreibungen):
    fallback = TaskQueue(tmp_path / "tasks.db")
    for b in beschreibungen:
        fallback.enqueue(
            agent_type="research",
            description=b,
            deliver_via="email",
            deliver_to=None,
            payload={},
        )
    return fallback


def _stati(fallback):
    with sqlite3.connect(fallback._db_path) as conn:
        return [r[0] for r in conn.execute("SELECT status FROM tasks ORDER BY id")]


@pytest.mark.parametrize(
    "fehler",
    [psycopg.DataError, psycopg.errors.UntranslatableCharacter, psycopg.IntegrityError],
)
def test_abgelehnte_zeile_blockiert_die_folgenden_nicht(tmp_path, monkeypatch, caplog, fehler):
    fallback = _puffer(tmp_path, "kaputt", "heil")
    angenommen: list = []
    monkeypatch.setattr(
        tasks_mod.psycopg, "connect", lambda *a, **k: _Conn({"kaputt": fehler}, angenommen)
    )

    RemoteTaskQueue("postgresql://x", fallback)._flush_fallback()

    assert angenommen == ["heil"]
    assert _stati(fallback) == ["failed", "synced"]
    assert fehler.__name__ in caplog.text
    assert GEHEIM not in caplog.text


def test_verbindungsfehler_laesst_den_puffer_stehen(tmp_path, monkeypatch, caplog):
    fallback = _puffer(tmp_path, "a", "b")
    monkeypatch.setattr(
        tasks_mod.psycopg,
        "connect",
        lambda *a, **k: _Conn({"a": psycopg.OperationalError}, []),
    )

    RemoteTaskQueue("postgresql://x", fallback)._flush_fallback()

    assert _stati(fallback) == ["pending", "pending"]
    assert caplog.text == ""


def _ohne_datenbank(monkeypatch):
    def weg(*a, **k):
        raise psycopg.OperationalError(GEHEIM)

    monkeypatch.setattr(tasks_mod.psycopg, "connect", weg)


def test_gepufferte_aufgabe_hat_fuers_modell_keine_id(tmp_path, monkeypatch):
    _ohne_datenbank(monkeypatch)
    queue = RemoteTaskQueue("postgresql://x", _puffer(tmp_path))

    ergebnis = handle_delegate_task({"description": "Fahrzeit", "deliver_via": "callback"}, queue)

    assert ergebnis["ok"] is True
    assert "task_id" not in ergebnis
    assert "nicht übergeben" in ergebnis["ack"]
    for args in ({"deliver_via": "email"}, {"deliver_via": "email", "task_id": None}):
        antwort = handle_zustellung_aendern(args, queue)
        assert antwort["ok"] is False
        assert "noch nicht übergeben" in antwort["error"]


def test_tasks_loggt_nur_den_fehlertyp(tmp_path, monkeypatch, caplog):
    _ohne_datenbank(monkeypatch)
    queue = RemoteTaskQueue("postgresql://x", _puffer(tmp_path))

    queue.enqueue(
        agent_type="research", description="x", deliver_via="email", deliver_to=None, payload={}
    )
    queue.als_zugestellt_melden(1)
    queue.zustellung_aendern(1, "email", "")

    assert caplog.text.count("OperationalError") == 3
    assert GEHEIM not in caplog.text


# --- 5: unbekannte Filter ----------------------------------------------------


async def test_unbekannte_filter_werden_gemeldet(monkeypatch):
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_URL", "https://example.test")
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_SECRET", "geheim")
    anfragen = []

    def handler(request):
        anfragen.append(request.url.params.get("filter"))
        return httpx.Response(200, json={"recipes": [{"id": "1", "title": "Dal"}], "total": 1})

    ergebnis = await recipes.handle_search_recipes(
        {"filter": ["quick", "vegan"]}, transport=httpx.MockTransport(handler)
    )

    assert anfragen == ["quick"]
    assert ergebnis["ignorierte_filter"] == ["vegan"]
    assert "vegan" in ergebnis["hinweis"]


# --- 6: Sitzungsabschluss ohne Zeile -----------------------------------------


def _keine_zeile(monkeypatch):
    monkeypatch.setattr(sprachkurs_call, "_verbinden", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(sprachkurs_call, "_sitzung_abschliessen", lambda conn, sid, **kw: False)
    notiert: list = []
    monkeypatch.setattr(sprachkurs_call, "_fehler_notieren", lambda *a: notiert.append(a))
    return notiert


def test_abschluss_ohne_zeile_geht_in_den_spool(tmp_path, monkeypatch, caplog):
    notiert = _keine_zeile(monkeypatch)
    eintrag = {"learner_utterance": "a", "correction": "A", "category": None}
    call = sprachkurs_call.SprachkursCall(
        settings=SimpleNamespace(sprachkurs_spool_dir=tmp_path / "spool"),
        session_id=5,
        level=1,
        vad_silence_ms=1,
        instructions="",
        offline=False,
    )
    call._fehler_puffer = [eintrag]

    ergebnis = call.abschliessen(
        duration_s=100, speech_ratio_learner=0.5, ended_by="hangup", transcript="t"
    )

    assert ergebnis["gespoolt"] is True
    daten = json.loads(next((tmp_path / "spool").glob("*.json")).read_text())
    assert daten["session_finalisiert"] is False
    assert daten["fehler"] == [eintrag]
    assert notiert == []
    assert any(r.levelno >= logging.ERROR for r in caplog.records)


def test_replay_ohne_zeile_laesst_die_datei_liegen(tmp_path, monkeypatch):
    _keine_zeile(monkeypatch)
    datei = tmp_path / "sitzung-1.json"
    datei.write_text(json.dumps({"session_id": 5, "session_finalisiert": False, "fehler": []}))
    settings = SimpleNamespace(sprachkurs_spool_dir=tmp_path, sprachkurs_lernende="Paula")

    ergebnis = sprachkurs_call.spool_nachtragen(settings, None)

    assert ergebnis == {"nachgetragen": 0, "fehlgeschlagen": 1}
    assert datei.exists()


# --- 7: Erinnerung -----------------------------------------------------------


def _claude(monkeypatch, parsed_output, stop_reason="end_turn"):
    async def parse(**kwargs):
        return SimpleNamespace(stop_reason=stop_reason, parsed_output=parsed_output)

    client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(parse=parse)))
    monkeypatch.setattr(erinnerung, "_get_client", lambda: client)


VERLAUF = [("Anrufer", "Ich koche am liebsten mit meiner Schwester in Ulm am Sonntag.")]


async def test_fehlende_antwort_wird_geloggt(monkeypatch, caplog):
    _claude(monkeypatch, None, stop_reason="max_tokens")
    assert await erinnerung.destilliere(VERLAUF) is None
    assert "max_tokens" in caplog.text


def test_zu_viele_fakten_werden_gekuerzt():
    fakten = [f"Fakt {i}." for i in range(MAX_FAKTEN + 1)]
    ergebnis = erinnerung.Erinnerung.model_validate({"fakten": fakten})
    assert ergebnis.fakten == fakten[:MAX_FAKTEN]


# --- 8: Argumente und Ergebnis -----------------------------------------------


def _session(handler):
    t = FakeTransport()
    s = RealtimeSession(transport=t, role=ROLES[0], on_audio=lambda b: None, tool_handler=handler)
    s._transition(SessionState.LISTENING)
    return t, s


def _aufruf(arguments):
    return {
        "type": "response.function_call_arguments.done",
        "name": "suggest_recipe",
        "call_id": "c1",
        "arguments": arguments,
    }


def _ausgaben(t):
    return [
        json.loads(m["item"]["output"]) for m in t.sent if m["type"] == "conversation.item.create"
    ]


@pytest.mark.parametrize("arguments", ['{"query": "' + GEHEIM, "[1]", "7"])
async def test_unlesbare_argumente_fuehren_nichts_aus(arguments, caplog):
    gelaufen = []
    t, s = _session(lambda name, args: gelaufen.append(args))

    await s._handle_server_event(_aufruf(arguments))

    assert gelaufen == []
    assert _ausgaben(t) == [{"ok": False, "error": "arguments unreadable"}]
    assert [m for m in t.sent if m["type"] == "response.create"]
    assert "Argumente unlesbar" in caplog.text
    assert GEHEIM not in caplog.text


async def test_nicht_serialisierbares_ergebnis_beendet_die_sitzung_nicht():
    t, s = _session(lambda name, args: {"ok": True, "wert": object()})

    await s._handle_server_event(_aufruf("{}"))

    assert _ausgaben(t) == [{"ok": False, "error": "result unreadable"}]


# --- 9 / #110: Auflegen waehrend des Neuverbindens ---------------------------


class _LangsameBridge:
    """verbinden() wartet ab dem zweiten Mal, bis der Test `weiter` setzt."""

    def __init__(self):
        self.weiter = asyncio.Event()
        self.wartet = asyncio.Event()
        self.anzahl = 0

    async def __call__(self, url, headers):
        self.anzahl += 1
        if self.anzahl > 1:
            self.wartet.set()
            await self.weiter.wait()
        return await netz_audio._standard_verbinden(url, headers)


async def test_stop_waehrend_des_neuleihens_gibt_gleich_zurueck():
    async with FakeBridge() as bridge:
        verbinden = _LangsameBridge()
        audio = NetzAudioIO(bridge.url, TOKEN, verbinden=verbinden)
        await audio.start_output()
        neu = asyncio.create_task(audio.neu_verbinden())
        await asyncio.wait_for(verbinden.wartet.wait(), 2)
        bridge.empfangen.clear()
        bridge.geschlossen.clear()

        await audio.stop()
        verbinden.weiter.set()
        await asyncio.wait_for(neu, 2)

        assert not audio.verbunden
        await asyncio.wait_for(bridge.geschlossen.wait(), 2)
        assert bridge.texte() == [{"type": "zurueckgeben"}]


async def test_neu_verbinden_nach_stop_leiht_nicht():
    async with FakeBridge() as bridge:
        verbinden = _LangsameBridge()
        audio = NetzAudioIO(bridge.url, TOKEN, verbinden=verbinden)
        await audio.start_output()
        await audio.stop()

        await asyncio.wait_for(audio.neu_verbinden(), 2)

        assert verbinden.anzahl == 1
        assert not audio.verbunden


async def test_neue_verbindung_hat_keine_alten_zeitstempel():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        audio._letzter_mic_frame = audio._letzter_signal_frame = 1.0
        audio._letzte_wiedergabe = 1.0

        await audio.neu_verbinden()

        assert audio.sekunden_seit_mic_frame() is None
        assert audio.sekunden_seit_signal() is None
        await audio.stop()


# --- 11: Content-Length, Fristen, task_id ------------------------------------


async def _roh(port, anfrage: bytes) -> tuple[int | None, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(anfrage)
    await writer.drain()
    antwort = await asyncio.wait_for(reader.read(), 2)
    writer.close()
    return (int(antwort.split()[1]) if antwort else None), antwort


def _post(pfad, laenge, koerper=b""):
    return (
        f"POST {pfad} HTTP/1.1\r\nX-Agent-Token: {TOKEN}\r\nContent-Length: {laenge}\r\n\r\n"
    ).encode() + koerper


async def _starte(art, gelaufen=None):
    gelaufen = [] if gelaufen is None else gelaufen
    if art == "rueckruf":
        srv = await rueckruf.start_server(
            lambda r: gelaufen.append(r) or True, host="127.0.0.1", port=0, pfad="/cb", token=TOKEN
        )
        pfad = "/cb"
    else:

        async def ausfuehren(name, args):
            gelaufen.append((name, args))
            return {"ok": True}

        srv = await werkzeugdienst.start_server(ausfuehren, host="127.0.0.1", port=0, token=TOKEN)
        pfad = "/werkzeuge/add_shopping_item"
    return srv, srv.sockets[0].getsockname()[1], pfad


@pytest.mark.parametrize("art", ["rueckruf", "werkzeuge"])
@pytest.mark.parametrize(
    ("laenge", "status"),
    [("-5", 400), ("abc", 400), ("", 400), ("\xb2", 400), (64 * 1024 + 1, 413), ("9" * 5000, 413)],
)
async def test_content_length(art, laenge, status):
    srv, port, pfad = await _starte(art)
    try:
        assert (await _roh(port, _post(pfad, laenge)))[0] == status
    finally:
        srv.close()


@pytest.mark.parametrize("anfrage", [b"POST /cb HTTP/1.1\r\n", _post("/cb", 10)])
async def test_rueckruf_wartet_nicht_ewig(anfrage, monkeypatch):
    monkeypatch.setattr(rueckruf, "KOPF_TIMEOUT_S", 0.05, raising=False)
    monkeypatch.setattr(rueckruf, "BODY_TIMEOUT_S", 0.05, raising=False)
    srv, port, _ = await _starte("rueckruf")
    try:
        assert (await _roh(port, anfrage))[0] is None  # Verbindung ohne Antwort zu
    finally:
        srv.close()


@pytest.mark.parametrize("task_id", ["abc", {"a": 1}, [1]])
async def test_unlesbare_task_id_ist_400(task_id):
    srv, port, pfad = await _starte("rueckruf")
    koerper = json.dumps({"task_id": task_id, "result": "x"}).encode()
    try:
        assert (await _roh(port, _post(pfad, len(koerper), koerper)))[0] == 400
    finally:
        srv.close()
