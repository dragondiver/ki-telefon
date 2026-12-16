"""Mikrofon bleibt stumm (#87, rundfunk#323).

1. Die Bridge schickt `wiedergabe aktiv:true` und nie `aktiv:false`
   (Ausgabe-Takt-Fehler): NetzAudioIO darf das Mikrofon nur bis kurz nach dem
   geschaetzten Ende des geschickten Tons sperren.
2. Hoerer -> Elektra -> Hoerer mit dem echten AudioIO (ohne PortAudio):
   Mikrofonframes des Hoerers erreichen nach der Rueckkehr die Sitzung.
"""

import asyncio

import pytest
from test_audio_umschalten import GesteuerterHook, SessionMitMikrofon, _bis
from test_call_manager import FakeDialer
from test_netz_audio import LAUT, TOKEN, FakeBridge
from test_restart_input import FakeAudioIO

from kitelefon import netz_audio
from kitelefon.call_manager import CallManager, CallState
from kitelefon.netz_audio import NetzAudioIO
from kitelefon.tasks import TaskQueue

BYTES_PRO_S = 24000 * 2


class HoererOhnePortAudio(FakeAudioIO):
    def start_output(self) -> None:
        self._loop = asyncio.get_running_loop()

    def feed(self, frame: bytes) -> None:
        self._einreihen(frame)


@pytest.mark.asyncio
async def test_ohne_aktiv_false_geht_das_mikro_nach_dem_geschaetzten_ende_wieder_durch():
    uhr = [0.0]
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN, uhr=lambda: uhr[0])
        await audio.start_output()
        await asyncio.wait_for(bridge.verliehen.wait(), 2.0)

        await audio.play(b"\x01\x00" * 48000)  # 2 s Ton
        await _bis(lambda: audio.frames_ans_geraet == 20)
        await bridge.sende({"type": "wiedergabe", "aktiv": True})
        await _bis(lambda: audio._geraet_spielt)
        assert audio.is_playing

        uhr[0] = 1.5  # Ton laeuft noch
        assert audio.is_playing
        uhr[0] = 2.0 + netz_audio.WIEDERGABE_NACHSPIELZEIT_S - 0.1
        assert audio.is_playing
        uhr[0] = 2.0 + netz_audio.WIEDERGABE_NACHSPIELZEIT_S + 0.1
        assert not audio.is_playing, "Rueckfall: Mikro darf wieder durch"
        assert audio._geraet_spielt is False
        await audio.stop()


@pytest.mark.asyncio
async def test_normales_aktiv_false_wirkt_weiter_sofort():
    uhr = [0.0]
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN, uhr=lambda: uhr[0])
        await audio.start_output()
        await audio.play(b"\x01\x00" * 48000)
        await _bis(lambda: audio.frames_ans_geraet == 20)
        await bridge.sende({"type": "wiedergabe", "aktiv": True})
        await _bis(lambda: audio._geraet_spielt)
        await bridge.sende({"type": "wiedergabe", "aktiv": False})
        await _bis(lambda: not audio._geraet_spielt)
        uhr[0] = 0.5  # hinter dem Sende-Nachlauf
        assert not audio.is_playing
        await audio.stop()


@pytest.mark.asyncio
async def test_mikro_frames_erreichen_die_sitzung_nach_dem_rueckfall():
    """Pumpe des CallManagers: Halbduplex sperrt, bis der Rueckfall greift."""
    uhr = [0.0]
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN, uhr=lambda: uhr[0])
        await audio.start_output()
        await audio.play(b"\x01\x00" * 48000)
        await _bis(lambda: audio.frames_ans_geraet == 20)
        await bridge.sende({"type": "wiedergabe", "aktiv": True})
        await _bis(lambda: audio._geraet_spielt)
        await bridge.sende(LAUT)
        await _bis(lambda: audio.frames_vom_geraet == 1)

        session = SessionMitMikrofon()

        async def pump():
            async for frame in audio.mic_frames():
                if audio.is_playing:
                    continue
                await session.send_mic_frame(frame)

        task = asyncio.create_task(pump())
        await asyncio.sleep(0.05)
        assert session.frames == []
        uhr[0] = 10.0
        await bridge.sende(LAUT)
        await _bis(lambda: len(session.frames) == 1)
        task.cancel()
        await audio.stop()


@pytest.mark.asyncio
async def test_hoerer_elektra_hoerer_mikro_kommt_an(tmp_path):
    hook = GesteuerterHook()
    hoerer = HoererOhnePortAudio()
    sessions: list[SessionMitMikrofon] = []

    def open_session(role, on_audio, tool_handler):
        s = SessionMitMikrofon()
        sessions.append(s)
        return s

    cm = CallManager(
        hookswitch=hook,
        dialer=FakeDialer(digit=1),
        audio=hoerer,
        open_session=open_session,
        queue=TaskQueue(tmp_path / "tasks.db"),
        ringback_repeats=1,
        ringback_tone_s=0.01,
        ringback_pause_s=0.01,
        dial_timeout_s=0.5,
        half_duplex=True,
    )
    async with FakeBridge() as bridge:
        lauf = asyncio.create_task(cm.run())
        await _bis(lambda: cm.state is CallState.IN_CALL and cm._mikro_task is not None)
        session = sessions[0]
        hoerer.start_input()
        hoerer.feed(LAUT)
        await _bis(lambda: len(session.frames) == 1)

        netz = NetzAudioIO(bridge.url, TOKEN)
        await cm.audio_umschalten(netz)
        await bridge.sende({"type": "wiedergabe", "aktiv": True})
        cm._on_audio_from_session(b"\x01\x00" * 4800)
        await bridge.sende({"type": "wiedergabe", "aktiv": False})
        await asyncio.sleep(0.2)

        await cm.audio_zurueck()
        assert cm._audio is hoerer
        vorher = len(session.frames)
        hoerer.feed(LAUT)
        await _bis(lambda: len(session.frames) == vorher + 1)

        hook.auflegen()
        await asyncio.wait_for(lauf, 3.0)
