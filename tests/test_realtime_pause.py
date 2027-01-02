"""Pause and resume of a RealtimeSession (remote_lesson.py needs both)."""

import asyncio

import pytest
from test_realtime import FakeTransport

from kitelefon.realtime import RealtimeSession, SessionState
from kitelefon.roles import ROLES


class Line:
    def __init__(self, tool_handler=lambda name, args: {"ok": True}):
        self.transport = FakeTransport()
        self.session = RealtimeSession(
            transport=self.transport,
            role=ROLES[0],
            on_audio=lambda pcm: None,
            tool_handler=tool_handler,
        )

    async def __aenter__(self):
        self.task = asyncio.create_task(self.session.run())
        await self.event("session.created")
        await self.event("session.updated")
        self.session.enable_mic()
        self.transport.sent.clear()
        return self

    async def __aexit__(self, *exc):
        await self.session.close()
        await self.task

    async def event(self, etype, **fields):
        self.transport.inject({"type": etype, **fields})
        await asyncio.sleep(0.01)

    def sent(self):
        return [m["type"] for m in self.transport.sent]


@pytest.mark.asyncio
async def test_pause_shuts_the_mic_and_resume_opens_it_with_a_hint():
    async with Line() as line:
        await line.session.pause()
        await line.session.send_mic_frame(b"\x01\x00")
        assert line.sent() == ["input_audio_buffer.clear"]
        line.transport.sent.clear()
        await line.session.resume("(back)")
        await line.session.send_mic_frame(b"\x01\x00")
        assert line.sent() == [
            "conversation.item.create",
            "response.create",
            "input_audio_buffer.append",
        ]
        assert line.transport.sent[0]["item"]["content"][0]["text"] == "(back)"


@pytest.mark.asyncio
async def test_pause_while_camille_speaks_cancels_her_answer():
    async with Line() as line:
        await line.event("response.created")
        await line.session.pause()
        assert line.sent() == ["response.cancel", "input_audio_buffer.clear"]


@pytest.mark.asyncio
async def test_resume_before_the_cancelled_answer_is_done_still_gets_an_answer():
    async with Line() as line:
        await line.event("response.created")
        await line.session.pause()
        await line.session.resume("(back)")
        assert "response.create" not in line.sent()  # the turn is still taken
        await line.event("response.done", response={"status": "cancelled"})
        assert line.sent()[-1] == "response.create"


@pytest.mark.asyncio
async def test_pause_in_mid_sentence_does_not_count_as_speaking_time():
    async with Line() as line:
        await line.event("input_audio_buffer.speech_started")
        await line.session.pause()
        before = line.session.sprechzeiten[0]
        assert line.session.state is SessionState.LISTENING
        await asyncio.sleep(0.05)
        await line.event("input_audio_buffer.speech_stopped")
        assert line.session.sprechzeiten[0] == before
        assert before < 0.05


@pytest.mark.asyncio
async def test_no_answer_starts_during_a_pause():
    finish_tool = asyncio.Event()

    async def slow_tool(name, args):
        await finish_tool.wait()
        return {"ok": True}

    async with Line(slow_tool) as line:
        line.transport.inject(
            {
                "type": "response.function_call_arguments.done",
                "name": "get_weather",
                "call_id": "c1",
                "arguments": "{}",
            }
        )
        await asyncio.sleep(0.01)
        await line.session.pause()
        finish_tool.set()
        await asyncio.sleep(0.01)
        assert "response.create" not in line.sent()
        # The server had accepted her last sentence just before the pause.
        line.transport.sent.clear()
        await line.event("response.created")
        assert line.sent() == ["response.cancel"]
