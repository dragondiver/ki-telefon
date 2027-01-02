"""A French lesson with Camille without the handset, on a device the bridge lends.

The kitchen display (rundfunk#28) is microphone, loudspeaker and face only. The
conversation runs here, with the same session, clock, error list and closing as
a call to digit 3, so a lesson in the kitchen counts like one on the phone. The
handset stays usable: this module shares nothing with `CallManager`.

    starting -> listening / thinking / speaking <-> paused -> ended

What differs from a call:

- Nobody hangs up. Two minutes of silence pause the lesson. The device goes back
  to the bridge, so Elektra answers again, and the lesson clock stands still.
- There is no "are you still there?" after 15 seconds. Somebody who stirs a pot
  is not gone.
- From minute 17 on, Camille leads to the end of the lesson. Nobody hangs up, so
  from then on a short silence ends the lesson instead of pausing it.
- If the device is lost, the lesson pauses. `resume()` borrows it again.

All pauses together last PAUSE_LIMIT_S at most. With the 21 minutes of the
lesson that stays below the 60 minutes after which OpenAI closes a Realtime
session (https://platform.openai.com/docs/guides/realtime-conversations).
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from kitelefon.audio import ANLASS_BARGEIN
from kitelefon.call_manager import MIC_TOT_S, Sitzungsuhr
from kitelefon.netz_audio import GeraetBesetzt, VerleihFehler
from kitelefon.sprachkurs_call import SprachkursNichtVerfuegbar

log = logging.getLogger(__name__)

PAUSE_AFTER_S = 120.0
PAUSE_LIMIT_S = 30 * 60.0
CLOSING_SILENCE_S = 45.0
START_TIMEOUT_S = 20.0
OPENING_GRACE_S = 5.0
TICK_S = 0.5

# Read by the model, hence German like every other prompt text.
RESUME_HINT = (
    "(Die Lernende war kurz weg und ist wieder da. Nimm den Faden mit einem kurzen "
    "Satz auf Französisch wieder auf. Sprich die Unterbrechung nicht an.)"
)

# open_session(on_audio, holder) -> session; finish(session, transcript, duration_s)
OpenLesson = Callable[[Callable[[bytes], None], dict[str, Any]], Any]
Finish = Callable[[Any, list[tuple[str, str]], float], Awaitable[None]]


class LessonRefused(RuntimeError):
    """The request does not fit the current state. The text is for the caller."""


class RemoteLesson:
    def __init__(
        self,
        *,
        open_session: OpenLesson,
        make_audio: Callable[[str], Any],
        finish: Finish,
        unavailable: Callable[[], str | None] = lambda: None,
        pause_after_s: float = PAUSE_AFTER_S,
        pause_limit_s: float = PAUSE_LIMIT_S,
        closing_silence_s: float = CLOSING_SILENCE_S,
        start_timeout_s: float = START_TIMEOUT_S,
        mic_dead_s: float = MIC_TOT_S,
        tick_s: float = TICK_S,
        clock_options: dict[str, float] | None = None,
    ):
        self._open_session = open_session
        self._make_audio = make_audio
        self._finish = finish
        self._unavailable = unavailable
        self._pause_after_s = pause_after_s
        self._pause_limit_s = pause_limit_s
        self._closing_silence_s = closing_silence_s
        self._start_timeout_s = start_timeout_s
        self._mic_dead_s = mic_dead_s
        self._tick_s = tick_s
        self._clock_options = clock_options or {}
        self._task: asyncio.Task | None = None
        self._lock = asyncio.Lock()
        self._playing: set[asyncio.Task] = set()
        self._reset("")

    def _reset(self, device: str) -> None:
        self._device = device
        self._phase = "off"  # off, starting, active, paused, ended
        self._reason = ""
        self._detail = ""
        self._end = asyncio.Event()
        self._session: Any = None
        self._audio: Any = None
        self._pump: asyncio.Task | None = None
        self._borrowed_at = 0.0
        self._began: float | None = None
        self._ended_at: float | None = None
        self._paused_since: float | None = None
        self._paused_total = 0.0
        self._last_activity = 0.0

    # --- Time ---------------------------------------------------------------------
    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def _paused_s(self) -> float:
        current = self._now() - self._paused_since if self._paused_since is not None else 0.0
        return self._paused_total + current

    def _lesson_time(self) -> float:
        """Loop time that stands still during pauses."""
        return self._now() - self._paused_s()

    def _duration_s(self) -> float:
        if self._began is None:
            return 0.0
        end = self._ended_at if self._ended_at is not None else self._lesson_time()
        return max(0.0, end - self._began)

    # --- What the display needs ---------------------------------------------------
    @property
    def state(self) -> str:
        if self._phase != "active":
            return self._phase
        if self._audio is not None and self._audio.is_playing:
            return "speaking"
        if self._session_state() == "assistant_responding":
            return "thinking"
        return "listening"

    def status(self) -> dict[str, Any]:
        """`reason` says why the lesson is paused or ended, `caption` is Camille's last sentence."""
        caption = ""
        for speaker, text in reversed(getattr(self._session, "verlauf", [])):
            if speaker != "Anrufer":
                caption = text
                break
        return {
            "state": self.state,
            "device": self._device,
            "reason": self._reason,
            "detail": self._detail,
            "caption": caption,
            "elapsed_s": int(self._duration_s()),
        }

    def _session_state(self) -> str:
        state = getattr(self._session, "state", None)
        return str(getattr(state, "value", state))

    # --- Commands -----------------------------------------------------------------
    async def start(self, device: str) -> None:
        """Begin a lesson. Returns at once, `status()` shows how the start goes."""
        if self._phase == "ended" and self._task is not None:
            # The last lesson is still being closed. That takes a second or two.
            await asyncio.wait({self._task}, timeout=10)
        if self._task is not None and not self._task.done():
            raise LessonRefused("a lesson is already running")
        problem = self._unavailable()
        if problem:
            raise LessonRefused(problem)
        self._reset(device)
        self._phase = "starting"
        self._task = asyncio.create_task(self._run())

    async def pause(self, reason: str = "requested") -> None:
        async with self._lock:
            if self._phase == "paused":
                return
            if self._phase != "active":
                raise LessonRefused(f"cannot pause, the lesson is {self._phase}")
            log.info("Lesson paused (%s)", reason)
            self._phase = "paused"
            self._reason = reason
            self._paused_since = self._now()
            try:
                await self._session.pause()
            except Exception:
                # The main loop notices the dead session and ends the lesson.
                log.warning("Pausing the session failed", exc_info=True)
            await self._return_device()

    async def resume(self) -> None:
        async with self._lock:
            if self._phase == "active":
                return
            if self._phase != "paused":
                raise LessonRefused(f"cannot resume, the lesson is {self._phase}")
            problem = self._unavailable()
            if problem:  # for example a lesson that began at the handset meanwhile
                raise LessonRefused(problem)
            try:
                audio = await self._borrow()
            except GeraetBesetzt as exc:
                raise LessonRefused(f"device busy: {exc.grund}") from exc
            except VerleihFehler as exc:
                log.warning("Resume: device not available", exc_info=True)
                raise LessonRefused("device not available") from exc
            if self._phase != "paused":  # ended while we were borrowing
                await self._stop_audio(audio)
                raise LessonRefused("the lesson has ended")
            self._paused_total = self._paused_s()
            self._paused_since = None
            self._phase = "active"
            self._reason = ""
            self._use_audio(audio)
            log.info("Lesson resumed, %.0f s of pauses so far", self._paused_total)
            try:
                await self._session.resume(RESUME_HINT)
            except Exception:
                log.warning("Resuming the session failed", exc_info=True)

    async def stop(self, reason: str = "requested") -> None:
        """End the lesson. The closing (database, evaluation) goes on in the background."""
        if self._phase in ("starting", "active", "paused"):
            self._end_with(reason)

    async def shutdown(self) -> None:
        """The service stops: end the lesson and wait until it is saved."""
        await self.stop("service_stopped")
        if self._task is not None:
            await asyncio.wait({self._task}, timeout=15)

    def _end_with(self, reason: str, detail: str = "") -> None:
        if self._phase == "ended":
            return
        self._ended_at = self._lesson_time()
        self._phase = "ended"
        self._reason = reason
        self._detail = detail
        self._end.set()

    # --- The lesson ---------------------------------------------------------------
    async def _run(self) -> None:
        log.info("Lesson starts on device %r", self._device)
        try:
            audio = await self._borrow()
        except GeraetBesetzt as exc:
            log.info("Lesson: device busy (%s)", exc.grund)
            self._end_with("device_busy", exc.grund)
            return
        except Exception:
            log.warning("Lesson: device not available", exc_info=True)
            self._end_with("device_unavailable")
            return
        # Keeps the session for the closing, separate from the one of the phone.
        holder: dict[str, Any] = {}
        session = clock_task = run_task = None
        try:
            if self._end.is_set():
                await self._stop_audio(audio)
                return
            self._use_audio(audio, pump=False)
            session = self._session = self._open_session(self._on_audio, holder)
            run_task = asyncio.create_task(session.run())
            if not await self._wait_until_ready(run_task):
                return
            self._began = self._last_activity = self._lesson_time()
            self._phase = "active"
            session.enable_mic()
            self._start_pump()
            await session.begruessen()
            clock = Sitzungsuhr(
                session,
                self._end,
                stille_nachfrage_max=0,
                zeit=self._lesson_time,
                pausiert=lambda: self._phase != "active",
                **self._clock_options,
            )
            session.uhr = clock  # the closing reads ended_by here
            clock_task = asyncio.create_task(clock.run())
            await self._watch(run_task, clock)
        except Exception:
            log.exception("Lesson failed")
            self._end_with("failed")
        finally:
            await self._close(session, holder, run_task, clock_task)

    async def _wait_until_ready(self, run_task: asyncio.Task) -> bool:
        deadline = self._now() + self._start_timeout_s
        while not self._end.is_set():
            if run_task.done():
                self._end_with(self._why_closed(run_task))
                return False
            if self._session_state() != "connecting":
                return True
            if self._now() >= deadline:
                log.error("Lesson: no session after %.0f s", self._start_timeout_s)
                self._end_with("connection_lost")
                return False
            await asyncio.sleep(0.05)
        return False

    @staticmethod
    def _why_closed(run_task: asyncio.Task) -> str:
        exc = None if run_task.cancelled() else run_task.exception()
        if isinstance(exc, SprachkursNichtVerfuegbar):
            return "course_unavailable"
        log.warning("Lesson: session closed (%s)", exc)
        return "connection_lost"

    async def _watch(self, run_task: asyncio.Task, clock: Sitzungsuhr) -> None:
        closing = False
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._end.wait(), self._tick_s)
            if self._end.is_set():
                # Set by stop() or by the lesson clock after 21 minutes.
                self._end_with("finished")
                return
            if run_task.done():
                self._end_with(self._why_closed(run_task))
                return
            if self._session_state() == "error":
                self._end_with("connection_lost")
                return
            if self._phase == "paused":
                if self._paused_s() >= self._pause_limit_s:
                    self._end_with("paused_too_long")
                    return
                continue
            if self._device_lost():
                await self._pause_if_active("device_lost")
                continue
            now = self._lesson_time()
            if self.state != "listening" or self._session_state() == "user_speaking":
                self._last_activity = now
            if clock.schluss_angesagt and not closing:
                closing = True
                self._last_activity = now  # she gets the full time from here
            silence = now - self._last_activity
            if closing and silence >= self._closing_silence_s:
                self._end_with("finished")
                return
            if not closing and silence >= self._pause_after_s:
                await self._pause_if_active("silence")

    async def _pause_if_active(self, reason: str) -> None:
        # stop() may have come first. Then there is nothing left to pause.
        with contextlib.suppress(LessonRefused):
            await self.pause(reason)

    def _device_lost(self) -> bool:
        if self._pump is None or self._pump.done():
            return True
        age = self._audio.sekunden_seit_mic_frame()
        if age is None:  # no frame yet since the device was borrowed
            age = self._now() - self._borrowed_at
        if age <= self._mic_dead_s:
            return False
        log.warning("Lesson: no microphone frame for %.1f s", age)
        return True

    async def _close(
        self,
        session: Any,
        holder: dict[str, Any],
        run_task: asyncio.Task | None,
        clock_task: asyncio.Task | None,
    ) -> None:
        self._end_with("failed")  # no effect if a reason is set
        async with self._lock:
            await self._return_device()
        if clock_task is not None:
            await self._cancel(clock_task)
        if session is None:
            return
        await self._let_opening_finish(holder, run_task)
        transcript = list(getattr(session, "verlauf", []))
        with contextlib.suppress(Exception):
            await session.close()
        if run_task is not None:
            await self._cancel(run_task)
        log.info("Lesson ended (%s) after %.0f s", self._reason, self._duration_s())
        try:
            await self._finish(holder.get("session"), transcript, self._duration_s())
        except Exception:
            log.exception("Closing the lesson failed")

    async def _let_opening_finish(
        self, holder: dict[str, Any], run_task: asyncio.Task | None
    ) -> None:
        """Wait for a database row that is being created right now.

        It is created in a thread, which a cancel does not stop. Without the wait
        the row would stay open forever, because nobody knows its id.
        """
        deadline = self._now() + OPENING_GRACE_S
        while "session" not in holder and run_task is not None and not run_task.done():
            if self._now() >= deadline:
                log.warning("Lesson: still opening after %.0f s, giving up", OPENING_GRACE_S)
                return
            await asyncio.sleep(0.05)

    @staticmethod
    async def _cancel(task: asyncio.Task) -> None:
        task.cancel()
        await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # fetched, otherwise asyncio complains

    # --- Device -------------------------------------------------------------------
    async def _borrow(self) -> Any:
        audio = self._make_audio(self._device)
        await audio.start_output()
        return audio

    def _use_audio(self, audio: Any, *, pump: bool = True) -> None:
        self._audio = audio
        self._borrowed_at = self._now()
        self._last_activity = self._lesson_time()
        if pump:
            self._start_pump()

    def _start_pump(self) -> None:
        audio, session = self._audio, self._session

        async def pump_mic() -> None:
            async for frame in audio.mic_frames():
                if not audio.is_playing:  # the device is half duplex
                    await session.send_mic_frame(frame)

        self._borrowed_at = self._now()
        self._pump = asyncio.create_task(pump_mic())

    async def _return_device(self) -> None:
        pump, self._pump = self._pump, None
        audio, self._audio = self._audio, None
        if pump is not None:
            await self._cancel(pump)
        if audio is not None:
            await self._stop_audio(audio)

    @staticmethod
    async def _stop_audio(audio: Any) -> None:
        try:
            await audio.stop()
        except Exception:
            log.warning("Returning the device failed", exc_info=True)

    def _on_audio(self, pcm: bytes) -> None:
        """Audio from the session. Empty bytes mean: she was interrupted."""
        audio = self._audio
        if audio is None or self._phase != "active":
            return
        task = asyncio.create_task(
            audio.play(pcm) if pcm else audio.clear_playback(anlass=ANLASS_BARGEIN)
        )
        self._playing.add(task)
        task.add_done_callback(self._playing.discard)
