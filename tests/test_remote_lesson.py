"""A lesson with Camille without the handset (rundfunk#28).

No bridge and no OpenAI: the device and the session are fakes, except in the
last test, which runs the real NetzAudioIO and RealtimeSession against a local
bridge.
"""

import asyncio
import contextlib

import pytest
from test_netz_audio import LAUT, TOKEN, FakeBridge
from test_realtime import FakeTransport

from kitelefon.netz_audio import GeraetBesetzt, NetzAudioIO, VerleihFehler
from kitelefon.realtime import RealtimeSession
from kitelefon.remote_lesson import RESUME_HINT, LessonRefused, RemoteLesson
from kitelefon.roles import ROLES
from kitelefon.sprachkurs_call import SprachkursNichtVerfuegbar


class FakeAudio:
    def __init__(self, error=None):
        self.error = error
        self.borrowed = self.returned = False
        self.is_playing = False
        self.played: list[bytes] = []
        self.cleared = 0
        self.mic: asyncio.Queue = asyncio.Queue()
        self.frame_age: float | None = 0.0

    async def start_output(self):
        if self.error:
            raise self.error
        self.borrowed = True

    async def stop(self):
        self.returned = True

    async def play(self, pcm):
        self.played.append(pcm)

    async def clear_playback(self, anlass=""):
        self.cleared += 1

    async def mic_frames(self):
        while (frame := await self.mic.get()) is not None:
            yield frame

    def sekunden_seit_mic_frame(self):
        return self.frame_age


class FakeSession:
    def __init__(self, on_audio, holder, error=None, state="listening"):
        self.on_audio = on_audio
        self.state = state
        self.verlauf = [("Camille", "Salut !"), ("Anrufer", "Bonjour")]
        self.sprechzeiten = (10.0, 5.0)
        self.calls: list = []
        self.frames: list[bytes] = []
        self.hints: list[str] = []
        self._error = error
        self._gone = asyncio.Event()
        holder["session"] = self

    async def run(self):
        if self._error:
            raise self._error
        await self._gone.wait()

    def hang(self):
        self._gone.set()

    def enable_mic(self):
        self.calls.append("enable_mic")

    async def begruessen(self):
        self.calls.append("begruessen")

    async def pause(self):
        self.calls.append("pause")

    async def resume(self, hint):
        self.calls.append(("resume", hint))

    async def nachfassen(self, text):
        self.hints.append(text)

    async def send_mic_frame(self, frame):
        self.frames.append(frame)

    async def close(self):
        self.calls.append("close")


class Kitchen:
    """A RemoteLesson with fakes, and what came out of it."""

    def __init__(self, *, audio_errors=(), session_error=None, session_state="listening", **kw):
        self.audios: list[FakeAudio] = []
        self.devices: list[str] = []
        self.sessions: list[FakeSession] = []
        self.finished: list[tuple] = []
        errors = list(audio_errors)

        def make_audio(device):
            self.devices.append(device)
            self.audios.append(FakeAudio(errors.pop(0) if errors else None))
            return self.audios[-1]

        def open_session(on_audio, holder):
            self.sessions.append(FakeSession(on_audio, holder, session_error, session_state))
            return self.sessions[-1]

        async def finish(session, transcript, duration_s):
            self.finished.append((session, transcript, duration_s))

        options = {"tick_s": 0.005, "pause_after_s": 60.0} | kw
        self.lesson = RemoteLesson(
            open_session=open_session, make_audio=make_audio, finish=finish, **options
        )

    async def until(self, state, reason=None):
        async with asyncio.timeout(2):
            while self.lesson.state != state:
                await asyncio.sleep(0.002)
        if reason is not None:
            assert self.lesson.status()["reason"] == reason

    async def returned(self, n=0):
        """The state changes first, the device goes back a moment later."""
        async with asyncio.timeout(2):
            while not self.audios[n].returned:
                await asyncio.sleep(0.002)

    async def closed(self):
        async with asyncio.timeout(2):
            while not self.finished:
                await asyncio.sleep(0.002)


@contextlib.asynccontextmanager
async def kitchen(**kw):
    k = Kitchen(**kw)
    try:
        yield k
    finally:
        await k.lesson.shutdown()


async def test_a_lesson_from_start_to_stop():
    async with kitchen() as k:
        assert k.lesson.state == "off"
        await k.lesson.start("kueche")
        assert k.lesson.state == "starting"
        await k.until("listening")
        assert k.devices == ["kueche"]
        session, audio = k.sessions[0], k.audios[0]
        assert session.calls == ["enable_mic", "begruessen"]

        audio.mic.put_nowait(b"mm")
        session.on_audio(b"pcm")
        session.on_audio(b"")
        await asyncio.sleep(0.01)
        assert session.frames == [b"mm"]
        assert audio.played == [b"pcm"] and audio.cleared == 1
        assert k.lesson.status()["caption"] == "Salut !"

        await k.lesson.stop()
        assert k.lesson.state == "ended"
        await k.closed()
        assert audio.returned
        assert session.calls[-1] == "close"
        assert k.finished[0][:2] == (session, session.verlauf)
        assert session.uhr.ended_by == "hangup"


async def test_states_for_the_face():
    async with kitchen() as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        k.sessions[0].state = "assistant_responding"
        assert k.lesson.state == "thinking"
        k.audios[0].is_playing = True
        assert k.lesson.state == "speaking"
        k.sessions[0].state = "listening"  # all generated, still to be heard
        assert k.lesson.state == "speaking"


async def test_mic_is_shut_while_the_device_plays():
    async with kitchen() as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        k.audios[0].is_playing = True
        k.audios[0].mic.put_nowait(b"echo")
        await asyncio.sleep(0.02)
        assert k.sessions[0].frames == []


async def test_silence_pauses_and_gives_the_device_back():
    async with kitchen(pause_after_s=0.05) as k:
        await k.lesson.start("kueche")
        await k.until("paused", reason="silence")
        await k.returned()
        assert "pause" in k.sessions[0].calls
        k.sessions[0].on_audio(b"late")
        await asyncio.sleep(0.01)
        assert k.audios[0].played == []
        assert k.finished == []  # the lesson is not over


@pytest.mark.parametrize("busy", ["user_speaking", "assistant_responding", "playing"])
async def test_no_pause_while_somebody_talks(busy):
    async with kitchen(pause_after_s=0.05) as k:
        await k.lesson.start("kueche")
        async with asyncio.timeout(1):
            while not k.sessions:
                await asyncio.sleep(0)
        if busy == "playing":
            k.audios[0].is_playing = True
        else:
            k.sessions[0].state = busy
        await asyncio.sleep(0.15)
        assert k.lesson.state != "paused"


async def test_resume_borrows_again_and_pauses_do_not_count():
    async with kitchen() as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.pause()
        await asyncio.sleep(0.3)
        await k.lesson.resume()
        assert k.lesson.state == "listening"
        assert k.devices == ["kueche", "kueche"]
        assert k.sessions[0].calls[-1] == ("resume", RESUME_HINT)
        k.audios[1].mic.put_nowait(b"mm")
        await asyncio.sleep(0.02)
        assert k.sessions[0].frames == [b"mm"]
        await k.lesson.stop()
        await k.closed()
        assert k.finished[0][2] < 0.2


async def test_lesson_clock_stands_still_during_a_pause():
    # One "minute" is 10 ms, so the lesson would be over after 210 ms.
    async with kitchen(clock_options={"minute_s": 0.01, "tick_s": 0.002}) as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.pause()
        before = list(k.sessions[0].hints)
        await asyncio.sleep(0.3)
        assert k.lesson.state == "paused"
        assert k.sessions[0].hints == before
        await k.lesson.resume()
        await k.until("ended", reason="finished")
        await k.closed()
        assert k.sessions[0].uhr.ended_by == "timer"


async def test_resume_with_a_busy_device_stays_paused():
    async with kitchen(audio_errors=[None, GeraetBesetzt("Gespräch läuft")]) as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.pause()
        with pytest.raises(LessonRefused, match="Gespräch läuft"):
            await k.lesson.resume()
        assert k.lesson.state == "paused"
        await k.lesson.resume()
        assert k.lesson.state == "listening"


@pytest.mark.parametrize("how", ["pump_ends", "no_frames"])
async def test_lost_device_pauses_the_lesson(how):
    async with kitchen() as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        if how == "pump_ends":
            k.audios[0].mic.put_nowait(None)
        else:
            k.audios[0].frame_age = 9.0
        await k.until("paused", reason="device_lost")
        await k.returned()


async def test_too_long_a_pause_ends_the_lesson_and_it_still_counts():
    async with kitchen(pause_limit_s=0.05) as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.pause()
        await k.until("ended", reason="paused_too_long")
        await k.closed()


async def test_silence_near_the_end_ends_instead_of_pausing():
    async with kitchen(
        closing_silence_s=0.03,
        pause_after_s=60.0,
        # 17 min = 1.02 s (leads to the end), 21 min = 1.26 s (hard end)
        clock_options={"minute_s": 0.06, "tick_s": 0.002},
    ) as k:
        await k.lesson.start("kueche")
        await k.until("ended", reason="finished")
        await k.closed()
        assert k.sessions[0].uhr.ended_by == "hangup"  # not the hard end


@pytest.mark.parametrize(
    ("error", "reason", "detail"),
    [
        (GeraetBesetzt("kein Gerät"), "device_busy", "kein Gerät"),
        (VerleihFehler("no route"), "device_unavailable", ""),
    ],
)
async def test_no_device_no_session(error, reason, detail):
    async with kitchen(audio_errors=[error]) as k:
        await k.lesson.start("kueche")
        await k.until("ended", reason=reason)
        assert k.lesson.status()["detail"] == detail
        assert k.sessions == []  # no lesson in the database, no cost
        await k.lesson.start("kueche")  # and the next try works
        await k.until("listening")


async def test_course_not_reachable_returns_the_device():
    async with kitchen(
        session_error=SprachkursNichtVerfuegbar("x"), session_state="connecting"
    ) as k:
        await k.lesson.start("kueche")
        await k.until("ended", reason="course_unavailable")
        await k.closed()
        assert k.audios[0].returned


@pytest.mark.parametrize("how", ["closed", "error"])
async def test_lost_connection_to_openai_ends_and_saves(how):
    async with kitchen() as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        if how == "closed":
            k.sessions[0].hang()
        else:
            k.sessions[0].state = "error"
        await k.until("ended", reason="connection_lost")
        await k.closed()
        assert k.audios[0].returned


async def test_no_answer_from_openai_gives_up():
    async with kitchen(session_state="connecting", start_timeout_s=0.03) as k:
        await k.lesson.start("kueche")
        await k.until("ended", reason="connection_lost")


async def test_refusals():
    problem = ["a lesson is running at the handset"]
    async with kitchen(unavailable=lambda: problem[0]) as k:
        with pytest.raises(LessonRefused, match="handset"):
            await k.lesson.start("kueche")
        for command in (k.lesson.pause, k.lesson.resume):
            with pytest.raises(LessonRefused):
                await command()
        await k.lesson.stop()  # nothing to stop, no error
        assert k.lesson.state == "off"
        problem[0] = None
        await k.lesson.start("kueche")
        with pytest.raises(LessonRefused, match="already"):
            await k.lesson.start("kueche")


async def test_stop_while_starting_returns_the_device():
    async with kitchen(session_state="connecting") as k:
        await k.lesson.start("kueche")
        async with asyncio.timeout(1):
            while not k.sessions:
                await asyncio.sleep(0)
        await k.lesson.stop()
        await k.closed()
        assert k.audios[0].returned


async def test_start_right_after_the_end_waits_for_the_closing():
    async with kitchen() as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.stop()
        await k.lesson.start("kueche")
        await k.until("listening")
        assert len(k.sessions) == 2 and len(k.finished) == 1


async def test_several_pauses_add_up_to_the_limit():
    async with kitchen(pause_limit_s=0.4) as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.pause()
        await asyncio.sleep(0.25)
        await k.lesson.resume()
        second = asyncio.get_running_loop().time()
        await k.lesson.pause()
        await k.until("ended", reason="paused_too_long")
        assert asyncio.get_running_loop().time() - second < 0.3  # not 0.4 again


async def test_resume_is_refused_while_the_handset_has_a_lesson():
    problem = [None]
    async with kitchen(unavailable=lambda: problem[0]) as k:
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.pause()
        problem[0] = "a lesson is running at the handset"
        with pytest.raises(LessonRefused, match="handset"):
            await k.lesson.resume()
        assert k.lesson.state == "paused" and len(k.audios) == 1


def _slow_borrowing(k, n):
    """Let the n-th device take its time. Returns (asked, go)."""
    asked, go = asyncio.Event(), asyncio.Event()
    make = k.lesson._make_audio

    def make_audio(device):
        audio = make(device)
        if len(k.audios) == n + 1:

            async def start_output():
                asked.set()
                await go.wait()

            audio.start_output = start_output
        return audio

    k.lesson._make_audio = make_audio
    return asked, go


async def test_stop_while_the_first_device_is_being_borrowed():
    async with kitchen() as k:
        asked, go = _slow_borrowing(k, 0)
        await k.lesson.start("kueche")
        await asyncio.wait_for(asked.wait(), 1)
        await k.lesson.stop()
        go.set()
        await k.returned()
        assert k.sessions == [] and k.finished == []


async def test_stop_while_resume_is_borrowing():
    async with kitchen() as k:
        asked, go = _slow_borrowing(k, 1)
        await k.lesson.start("kueche")
        await k.until("listening")
        await k.lesson.pause()
        resume = asyncio.create_task(k.lesson.resume())
        await asyncio.wait_for(asked.wait(), 1)
        await k.lesson.stop()
        go.set()
        with pytest.raises(LessonRefused, match="ended"):
            await resume
        await k.returned(1)
        await k.closed()
        assert len(k.finished) == 1


async def test_stop_while_the_database_row_is_being_created():
    """The thread that creates the row goes on after a cancel. The row must be closed."""
    async with kitchen(session_state="connecting") as k:
        opened = asyncio.Event()
        make = k.lesson._open_session

        def open_session(on_audio, holder):
            session = make(on_audio, {})
            run = session.run

            async def slow_run():
                await opened.wait()
                holder["session"] = session
                await run()

            session.run = slow_run
            return session

        k.lesson._open_session = open_session
        await k.lesson.start("kueche")
        async with asyncio.timeout(1):
            while not k.sessions:
                await asyncio.sleep(0)
        await k.lesson.stop()
        await asyncio.sleep(0.05)
        opened.set()
        await k.closed()
        assert k.finished[0][0] is k.sessions[0]


async def test_with_the_real_device_and_session():
    """Bridge protocol and OpenAI events together, over a real websocket."""
    transport, finished = FakeTransport(), []

    def open_session(on_audio, holder):
        holder["session"] = RealtimeSession(
            transport=transport, role=ROLES[0], on_audio=on_audio, tool_handler=lambda n, a: {}
        )
        return holder["session"]

    async def finish(session, transcript, duration_s):
        finished.append(transcript)

    async def until(condition):
        async with asyncio.timeout(3):
            while not condition():
                await asyncio.sleep(0.005)

    def sent(kind):
        return [m for m in transport.sent if m["type"] == kind]

    async with FakeBridge() as bridge:
        lesson = RemoteLesson(
            open_session=open_session,
            make_audio=lambda device: NetzAudioIO(bridge.url, TOKEN, geraet=device),
            finish=finish,
            tick_s=0.01,
        )
        await lesson.start("kueche")
        transport.inject({"type": "session.created"})
        transport.inject({"type": "session.updated"})
        await until(lambda: sent("response.create"))  # the greeting
        await bridge.sende(LAUT)
        await until(lambda: sent("input_audio_buffer.append"))
        transport.inject({"type": "response.created"})
        transport.inject({"type": "response.output_audio.delta", "delta": "AAAA" * 200})
        transport.inject({"type": "response.output_audio_transcript.done", "transcript": "Salut !"})
        await until(lambda: bridge.audio())
        assert lesson.status()["caption"] == "Salut !"

        await lesson.pause()
        assert bridge.texte()[-1] == {"type": "zurueckgeben"}
        transport.inject({"type": "response.done"})
        await lesson.resume()
        assert bridge.anfragen == [{"type": "verleihen", "geraet": "kueche"}] * 2
        await until(lambda: len(sent("response.create")) == 2)
        await lesson.stop()
        await until(lambda: finished)
        assert finished == [[(ROLES[0]["name"], "Salut !")]]
