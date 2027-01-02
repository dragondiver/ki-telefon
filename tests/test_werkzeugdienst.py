"""Werkzeug-Dienst: telefon-ai stellt seine Werkzeuge anderen Geräten bereit (rundfunk#31)."""

import asyncio
import json

import pytest

from kitelefon.remote_lesson import LessonRefused
from kitelefon.tools import ALL_TOOL_SCHEMAS
from kitelefon.werkzeugdienst import FERN_WERKZEUGE, start_server


async def _anfrage(port, pfad, *, methode="GET", koerper=b"", token="geheim"):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    kopf = [
        f"{methode} {pfad} HTTP/1.1",
        "Host: kitelefon.local",
        f"Content-Length: {len(koerper)}",
    ]
    if token is not None:
        kopf.append(f"X-Agent-Token: {token}")
    writer.write(("\r\n".join(kopf) + "\r\n\r\n").encode() + koerper)
    await writer.drain()
    roh = await reader.read()
    writer.close()
    status = int(roh.split(b" ", 2)[1])
    body = roh.split(b"\r\n\r\n", 1)[1]
    return status, (json.loads(body) if body else None)


class FakeQueue:
    def __init__(self):
        self.aufgaben = []

    def enqueue(self, **felder):
        self.aufgaben.append(felder)
        return 7


class FakeMailQueue:
    def __init__(self):
        self.gesehen = []

    def mail_aus_gespraech(self, betreff, text, an):
        self.gesehen.append((betreff, text, an))
        return 7


@pytest.fixture
async def dienst():
    aufrufe = []

    async def ausfuehren(name, args):
        aufrufe.append((name, args))
        if name == "add_shopping_item":
            return {"ok": True, "hinweis": f"{args['name']} steht auf der Liste"}
        return {"ok": False, "error": f"unknown tool: {name}"}

    srv = await start_server(ausfuehren, host="127.0.0.1", port=0, token="geheim")
    port = srv.sockets[0].getsockname()[1]
    try:
        yield port, aufrufe
    finally:
        srv.close()
        await srv.wait_closed()


async def test_liste_liefert_die_fernbedienbaren_werkzeuge(dienst):
    port, _ = dienst
    status, antwort = await _anfrage(port, "/werkzeuge")
    assert status == 200
    namen = [w["name"] for w in antwort["werkzeuge"]]
    assert "add_shopping_item" in namen and "spotify_play" in namen and "delegate_task" in namen
    # Nur mit laufendem Rueckruf sinnvoll — bleibt drinnen.
    assert "ergebnis_per_mail" not in namen
    # Mail aus dem Gespraech darf auch Elektra (#63).
    assert "per_mail_schicken" in namen
    assert all(w in [s["name"] for s in ALL_TOOL_SCHEMAS] for w in namen)
    assert set(namen) == set(FERN_WERKZEUGE)


async def test_aufruf_fuehrt_das_werkzeug_aus_und_gibt_das_ergebnis_zurueck(dienst):
    port, aufrufe = dienst
    status, antwort = await _anfrage(
        port,
        "/werkzeuge/add_shopping_item",
        methode="POST",
        koerper=json.dumps({"name": "Brötchen", "amount": 6, "unit": "Stück"}).encode(),
    )
    assert status == 200, antwort
    assert antwort["ergebnis"]["hinweis"] == "Brötchen steht auf der Liste"
    assert aufrufe == [("add_shopping_item", {"name": "Brötchen", "amount": 6, "unit": "Stück"})]


async def test_abweisungen(dienst):
    port, aufrufe = dienst
    s1, _ = await _anfrage(port, "/werkzeuge", token="falsch")
    s2, _ = await _anfrage(port, "/werkzeuge", token=None)
    s3, _ = await _anfrage(port, "/werkzeuge/ergebnis_per_mail", methode="POST", koerper=b"{}")
    s4, _ = await _anfrage(port, "/werkzeuge/gibt_es_nicht", methode="POST", koerper=b"{}")
    s5, _ = await _anfrage(port, "/werkzeuge/add_shopping_item", methode="POST", koerper=b"kaputt")
    s6, _ = await _anfrage(port, "/irgendwas")
    assert (s1, s2, s3, s4, s5, s6) == (401, 401, 404, 404, 400, 404)
    assert aufrufe == []


async def test_per_mail_schicken_ueber_den_dienst_mit_empfaengerpruefung(monkeypatch):
    from kitelefon.tools import handle_per_mail_schicken

    monkeypatch.setattr("kitelefon.personen.EMPFAENGER", ["florian"])
    monkeypatch.setattr("kitelefon.personen.ERLAUBTE_ADRESSEN", [])
    queue = FakeMailQueue()

    async def ausfuehren(name, args):
        assert name == "per_mail_schicken"
        return handle_per_mail_schicken(args, queue)

    srv = await start_server(ausfuehren, host="127.0.0.1", port=0, token="geheim")
    port = srv.sockets[0].getsockname()[1]
    try:
        s1, a1 = await _anfrage(
            port,
            "/werkzeuge/per_mail_schicken",
            methode="POST",
            koerper=json.dumps({"an": "florian", "betreff": "B", "text": "T"}).encode(),
        )
        s2, a2 = await _anfrage(
            port,
            "/werkzeuge/per_mail_schicken",
            methode="POST",
            koerper=json.dumps({"an": "fremd@example.org", "betreff": "B", "text": "T"}).encode(),
        )
    finally:
        srv.close()
        await srv.wait_closed()
    assert s1 == 200 and a1["ergebnis"]["ok"] is True and a1["ergebnis"]["task_id"] == 7
    assert s2 == 200 and a2["ergebnis"]["ok"] is False
    assert queue.gesehen == [("B", "T", "florian")]


def test_settings_haben_den_dienst_standardmaessig_aus(monkeypatch, ohne_kitelefon_env):
    from kitelefon.config import Settings

    monkeypatch.setenv("OPENAI_API_KEY", "x")
    s = Settings(_env_file=None)
    assert s.werkzeug_port == 0 and s.werkzeug_token == ""


def test_katalog_enthaelt_die_haushalts_werkzeuge():
    namen = {s["name"] for s in ALL_TOOL_SCHEMAS if s["name"] in FERN_WERKZEUGE}

    assert {"web_suche", "merke", "erinnere", "vergiss"} <= namen


async def test_fernaufruf_per_mail_schicken_loggt_keine_argumente(caplog):
    import logging

    async def ausfuehren(name, args):
        return {"ok": True}

    srv = await start_server(ausfuehren, host="127.0.0.1", port=0, token="geheim")
    port = srv.sockets[0].getsockname()[1]
    try:
        with caplog.at_level(logging.INFO):
            await _anfrage(
                port,
                "/werkzeuge/per_mail_schicken",
                methode="POST",
                koerper=json.dumps({"betreff": "GEHEIMBETREFF", "text": "GEHEIMTEXT"}).encode(),
            )
    finally:
        srv.close()
        await srv.wait_closed()
    assert "Fernaufruf per_mail_schicken" in caplog.text
    assert "GEHEIM" not in caplog.text


async def test_body_ohne_daten_haelt_die_verbindung_nicht_endlos(dienst, monkeypatch):
    """Content-Length ohne Body: der Dienst gibt nach der Frist auf und schliesst (#97)."""
    from kitelefon import werkzeugdienst

    monkeypatch.setattr(werkzeugdienst, "BODY_TIMEOUT_S", 0.2)
    port, aufrufe = dienst
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        b"POST /werkzeuge/add_shopping_item HTTP/1.1\r\nHost: x\r\n"
        b"Content-Length: 65536\r\nX-Agent-Token: geheim\r\n\r\n"
    )
    await writer.drain()
    try:
        roh = await asyncio.wait_for(reader.read(), timeout=3)
    finally:
        writer.close()
    assert roh == b"", "Verbindung wird ohne Antwort geschlossen"
    assert aufrufe == []


async def test_fehler_beim_mailwerkzeug_verraet_weder_log_noch_antwort(caplog):
    """#104: der Ausnahmetext kann Empfaenger und Mailtext enthalten."""

    async def ausfuehren(name, args):
        raise ValueError(f"kaputt: {args['text']} an {args['an']}")

    srv = await start_server(ausfuehren, host="127.0.0.1", port=0, token="geheim")
    try:
        status, antwort = await _anfrage(
            srv.sockets[0].getsockname()[1],
            "/werkzeuge/per_mail_schicken",
            methode="POST",
            koerper=json.dumps({"text": "streng vertraulich", "an": "a@example.org"}).encode(),
        )
    finally:
        srv.close()
        await srv.wait_closed()
    assert status == 200
    assert antwort["ergebnis"] == {"ok": False, "error": "ValueError"}
    assert "per_mail_schicken fehlgeschlagen: ValueError" in caplog.text
    assert "vertraulich" not in caplog.text
    assert "a@example.org" not in caplog.text
    assert "Traceback" not in caplog.text


@pytest.mark.parametrize(
    "erwartet,gesendet,status",
    [
        ("geheim", "gehäim".encode(), 401),
        ("gehäim", b"falsch", 401),
        ("gehäim", "gehäim".encode(), 200),
        ("gehäim", "gehäim".encode("latin-1"), 200),  # so sendet urllib
        ("voilà", "voilà".encode(), 200),  # endet auf 0xA0
    ],
)
async def test_token_mit_umlaut(erwartet, gesendet, status):
    async def ausfuehren(name, args):
        return {}

    srv = await start_server(ausfuehren, host="127.0.0.1", port=0, token=erwartet)
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", srv.sockets[0].getsockname()[1])
        writer.write(b"GET /werkzeuge HTTP/1.1\r\nX-Agent-Token: " + gesendet + b"\r\n\r\n")
        roh = await reader.read()
        writer.close()
    finally:
        srv.close()
        await srv.wait_closed()
    assert roh.startswith(f"HTTP/1.1 {status} ".encode())


# --- A lesson with Camille on a borrowed device (remote_lesson.py) ---


class FakeLesson:
    def __init__(self):
        self.calls = []
        self.refuse = None

    def status(self):
        return {"state": "listening"}

    async def _do(self, *call):
        if self.refuse:
            raise LessonRefused(self.refuse)
        self.calls.append(call)

    async def start(self, device):
        await self._do("start", device)

    async def pause(self):
        await self._do("pause")

    async def resume(self):
        await self._do("resume")

    async def stop(self):
        await self._do("stop")


@pytest.fixture
async def lesson_service():
    async def no_tools(name, args):
        raise AssertionError("no tool expected")

    lesson = FakeLesson()
    srv = await start_server(no_tools, host="127.0.0.1", port=0, token="geheim", lesson=lesson)
    try:
        yield srv.sockets[0].getsockname()[1], lesson
    finally:
        srv.close()
        await srv.wait_closed()


async def test_lesson_commands(lesson_service):
    port, lesson = lesson_service
    assert await _anfrage(port, "/lesson") == (200, {"state": "listening"})
    for path, body in [
        ("start", b""),
        ("start", b'{"device": "buero"}'),
        ("pause", b""),
        ("resume", b""),
        ("stop", b""),
    ]:
        status, answer = await _anfrage(port, f"/lesson/{path}", methode="POST", koerper=body)
        assert (status, answer) == (200, {"state": "listening"})
    assert lesson.calls == [
        ("start", "kueche"),
        ("start", "buero"),
        ("pause",),
        ("resume",),
        ("stop",),
    ]


async def test_lesson_rejects(lesson_service):
    port, lesson = lesson_service
    assert (await _anfrage(port, "/lesson", token="falsch"))[0] == 401
    assert (await _anfrage(port, "/lesson/start", methode="POST", token=None))[0] == 401
    assert (await _anfrage(port, "/lesson/start"))[0] == 404  # GET must not start anything
    assert (await _anfrage(port, "/lesson/status", methode="POST"))[0] == 404
    assert (await _anfrage(port, "start", methode="POST"))[0] == 404
    for body in (b"kaputt", b"[]", b'{"device": 3}', b'{"device": " "}', b"\xff"):
        status, _ = await _anfrage(port, "/lesson/start", methode="POST", koerper=body)
        assert status == 400, body
    assert lesson.calls == []
    lesson.refuse = "a lesson is already running"
    status, answer = await _anfrage(port, "/lesson/start", methode="POST")
    assert status == 409
    assert answer == {"message": lesson.refuse, "lesson": {"state": "listening"}}


async def test_without_a_lesson_the_paths_do_not_exist(dienst):
    port, _ = dienst
    assert (await _anfrage(port, "/lesson"))[0] == 404
    assert (await _anfrage(port, "/lesson/start", methode="POST"))[0] == 404
