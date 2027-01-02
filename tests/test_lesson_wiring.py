"""The wiring in `_async_main`: HTTP command -> bridge -> session -> database.

Each part has its own tests. This one exists because a gap between the parts
stays invisible there (see the docstring of `_Lazy`).
"""

import asyncio
import logging

import pytest
from test_netz_audio import TOKEN, FakeBridge
from test_realtime import FakeTransport
from test_werkzeugdienst import _anfrage

from kitelefon import __main__ as main_modul
from kitelefon.config import Settings


class FakeCall:
    session_id = 7
    vad_silence_ms = 2500
    instructions = "Du bist Camille."

    def __init__(self):
        self.closed = []

    def abschliessen(self, **fields):
        self.closed.append(fields)
        return {"gespoolt": False, "session_id": 7}


@pytest.fixture
def root_logger():
    """`_async_main` adds handlers to the root logger. Take them off again."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    for handler in root.handlers[:]:
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)


@pytest.mark.asyncio
async def test_a_lesson_over_http_reaches_the_database(tmp_path, monkeypatch, root_logger):
    monkeypatch.chdir(tmp_path)
    transport, call, ports, over = FakeTransport(), FakeCall(), [], asyncio.Event()

    async def open_websocket(model, key):
        assert model == "gpt-realtime-2.1-mini"  # Camille's model, not that of the others
        return transport

    async def until(condition):
        async with asyncio.timeout(5):
            while not await condition():
                await asyncio.sleep(0.01)

    real_start = main_modul.start_werkzeug_server

    async def start_service(*args, **kw):
        server = await real_start(*args, **(kw | {"port": 0}))
        ports.append(server.sockets[0].getsockname()[1])
        return server

    async with FakeBridge() as bridge:
        settings = Settings(
            _env_file=None,
            platform="pi",
            OPENAI_API_KEY="test",
            db_path=tmp_path / "tasks.db",
            bell_enabled=False,
            werkzeug_port=1,
            werkzeug_host="127.0.0.1",
            werkzeug_token="geheim",
            rundfunk_verleih_url=bridge.url,
            rundfunk_agent_token=TOKEN,
            sprachkurs_lernende="Paula",
            tasks_database_url=None,
        )
        monkeypatch.delenv("HA_URL", raising=False)
        for name, value in {
            "load_dotenv": lambda: None,
            "load_settings": lambda: settings,
            "make_hookswitch": lambda platform: None,
            "make_dialer": lambda platform: None,
            "AudioIO": lambda: None,
            "rolle_verfuegbar": lambda digit: True,
            "open_websocket": open_websocket,
            "start_sprachkurs_call": lambda settings: call,
            "start_werkzeug_server": start_service,
        }.items():
            monkeypatch.setattr(main_modul, name, value)
        monkeypatch.setattr(main_modul.themenurteil, "get_client", lambda: None)
        monkeypatch.setattr(main_modul.sprachkurs_modul, "sprachkurs_verfuegbar", lambda: False)
        monkeypatch.setattr(main_modul.CallManager, "run", lambda self: over.wait())

        service = asyncio.create_task(main_modul._async_main())

        async def started():
            return bool(ports) or service.done()

        await until(started)

        async def state():
            return (await _anfrage(ports[0], "/lesson", token="geheim"))[1]["state"]

        async def listening():
            return await state() == "listening"

        async def closed():
            return bool(call.closed)

        assert await state() == "off"
        monkeypatch.setattr(main_modul.CallManager, "sprachkurs_laeuft", True)
        status, answer = await _anfrage(ports[0], "/lesson/start", methode="POST")
        assert status == 409 and "handset" in answer["message"]
        monkeypatch.setattr(main_modul.CallManager, "sprachkurs_laeuft", False)
        status, _ = await _anfrage(ports[0], "/lesson/start", methode="POST")
        assert status == 200
        transport.inject({"type": "session.created"})
        transport.inject({"type": "session.updated"})
        await until(listening)
        assert bridge.anfragen == [{"type": "verleihen", "geraet": "kueche"}]
        session = next(m for m in transport.sent if m["type"] == "session.update")["session"]
        assert "Camille" in session["instructions"]
        assert {"note_error", "get_news_fr", "get_weather"} == {t["name"] for t in session["tools"]}
        transport.inject({"type": "response.output_audio_transcript.done", "transcript": "Salut !"})
        await asyncio.sleep(0.05)

        # No stop command: the service itself goes down and must still save the lesson.
        over.set()
        await asyncio.wait_for(service, 5)
        assert await closed()
        assert call.closed[0]["transcript"] == "Camille: Salut !"
        assert call.closed[0]["ended_by"] == "hangup"
        assert bridge.texte()[-1] == {"type": "zurueckgeben"}
