"""NetzAudioIO gegen eine Fake-Bridge im Prozess (Freisprechen, #38 Bauabschnitt 2).

Die Bridge hier spricht den Vertrag aus rundfunk/src/rundfunk/verleih.py
(rundfunk#88): Token-Header, `verleihen` → `verliehen`/`besetzt`, Binaer-
frames in beide Richtungen, `leeren`, `zurueckgeben`, `wiedergabe`,
`geraet_weg`, 4401 bei falschem Token. Kein Geraet, kein Netz nach draussen,
kein Ton auf dem Mac — ein echter websockets-Server auf 127.0.0.1.
"""

import asyncio
import base64
import contextlib
import hashlib
import json

import pytest
import websockets

from kitelefon import netz_audio
from kitelefon.netz_audio import GeraetBesetzt, NetzAudioIO, VerleihFehler

TOKEN = "test-token"
STILL = b"\x00" * 2880  # 60 ms Nullen
LAUT = b"\x00\x10" * 1440  # 60 ms mit Pegel 4096


class FakeBridge:
    """Ein Verleih-Endpunkt wie in rundfunk: nimmt genau einen Client an."""

    def __init__(self, *, besetzt: str | None = None, stumm: bool = False):
        self.besetzt = besetzt
        self.stumm = stumm  # nimmt `verleihen` an und antwortet nie
        self.angefragt = asyncio.Event()
        self.anfragen: list[dict] = []  # every `verleihen`, one per connection
        self.empfangen: list[bytes | str] = []  # alles vom Client nach `verleihen`
        self.verliehen = asyncio.Event()
        self.geschlossen = asyncio.Event()
        self._ws = None
        self._server = None
        self.url = ""

    async def __aenter__(self):
        self._server = await websockets.serve(self._handler, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.url = f"ws://127.0.0.1:{port}/verleih"
        return self

    async def __aexit__(self, *exc):
        self._server.close()
        await self._server.wait_closed()

    async def _handler(self, ws):
        if ws.request.headers.get("X-Agent-Token") != TOKEN:
            await ws.close(4401, "Token")
            return
        erste = json.loads(await ws.recv())
        self.anfragen.append(erste)
        assert erste["type"] == "verleihen"
        self.angefragt.set()
        if self.stumm:
            await ws.wait_closed()
            self.geschlossen.set()
            return
        if self.besetzt is not None:
            await ws.send(json.dumps({"type": "besetzt", "grund": self.besetzt}))
            await ws.close()
            return
        self._ws = ws
        await ws.send(json.dumps({"type": "verliehen"}))
        self.verliehen.set()
        try:
            async for nachricht in ws:
                self.empfangen.append(nachricht)
                if nachricht == json.dumps({"type": "zurueckgeben"}):
                    await ws.close()
                    break
        except websockets.ConnectionClosed:
            pass
        finally:
            self.geschlossen.set()

    async def sende(self, daten: bytes | dict) -> None:
        if isinstance(daten, dict):
            daten = json.dumps(daten)
        await self._ws.send(daten)

    async def geraet_weg(self) -> None:
        await self.sende({"type": "geraet_weg"})
        await self._ws.close()

    def texte(self) -> list[dict]:
        return [json.loads(m) for m in self.empfangen if isinstance(m, str)]

    def audio(self) -> bytes:
        return b"".join(m for m in self.empfangen if isinstance(m, bytes))


async def _bis(bedingung, timeout=2.0):
    frist = asyncio.get_running_loop().time() + timeout
    while not bedingung():
        assert asyncio.get_running_loop().time() < frist, "Bedingung nicht erreicht"
        await asyncio.sleep(0.01)


async def _erstes_frame(audio: NetzAudioIO) -> bytes:
    it = audio.mic_frames()
    frame = await asyncio.wait_for(anext(it), 2.0)
    await it.aclose()
    return frame


@pytest.mark.asyncio
async def test_verliehen_frames_fliessen_in_beide_richtungen():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        audio.start_input()
        assert audio.verbunden

        await bridge.sende(LAUT)
        assert await _erstes_frame(audio) == LAUT

        pcm = bytes(range(256)) * 50  # 12800 Bytes -> 3 Stuecke (4800/4800/3200)
        await audio.play(pcm)
        await _bis(lambda: len(bridge.audio()) == len(pcm))
        stuecke = [m for m in bridge.empfangen if isinstance(m, bytes)]
        assert [len(s) for s in stuecke] == [4800, 4800, 3200]
        assert bridge.audio() == pcm

        await audio.stop()
        await asyncio.wait_for(bridge.geschlossen.wait(), 2.0)
        assert bridge.texte()[-1] == {"type": "zurueckgeben"}
        assert not audio.verbunden
        await audio.stop()  # idempotent


@pytest.mark.asyncio
async def test_besetzt_wirft_geraet_besetzt():
    async with FakeBridge(besetzt="Radio läuft") as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        with pytest.raises(GeraetBesetzt) as info:
            await audio.start_output()
        assert info.value.grund == "Radio läuft"
        assert not audio.verbunden


@pytest.mark.asyncio
async def test_falsches_token_wirft_verleihfehler():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, "falsch", verleih_timeout_s=1.0)
        with pytest.raises(VerleihFehler, match="4401"):
            await audio.start_output()
        assert not audio.verbunden


@pytest.mark.asyncio
async def test_ohne_bridge_wirft_verleihfehler():
    audio = NetzAudioIO("ws://127.0.0.1:1/verleih", TOKEN)
    with pytest.raises(VerleihFehler, match="keine Verbindung"):
        await audio.start_output()


@pytest.mark.asyncio
async def test_leeren_verwirft_die_warteschlange_und_meldet_der_bridge():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        # Sender noch nicht dran: play() reiht nur ein, clear_playback() wirft weg.
        await audio.play(b"\x01" * 48000)
        await audio.clear_playback()
        await _bis(lambda: bridge.texte() and bridge.texte()[-1] == {"type": "leeren"})
        assert bridge.audio() == b""
        await audio.stop()


@pytest.mark.asyncio
async def test_wiedergabe_steuert_is_playing():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        assert not audio.is_playing
        await bridge.sende({"type": "wiedergabe", "aktiv": True})
        await _bis(lambda: audio.is_playing)
        await bridge.sende({"type": "wiedergabe", "aktiv": False})
        await _bis(lambda: not audio.is_playing)
        await audio.stop()


@pytest.mark.asyncio
async def test_wachhund_helfer_sehen_wiedergabe_als_puls_und_signal():
    """30 s Wiedergabe ohne ein einziges Mikrofonframe darf nicht als Tod gelten."""
    uhr = [1000.0]
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN, uhr=lambda: uhr[0])
        await audio.start_output()
        assert audio.sekunden_seit_mic_frame() is None
        assert audio.sekunden_seit_signal() is None

        await bridge.sende(STILL)
        await _bis(lambda: audio.frames_vom_geraet == 1)
        uhr[0] += 3.0
        assert audio.sekunden_seit_mic_frame() == pytest.approx(3.0)
        assert audio.sekunden_seit_signal() is None  # Nullen sind kein Signal

        await audio.play(
            b"\x01\x00" * 24000 * 30
        )  # 30 s Ton ans Geraet (#87: Rueckfall-Schaetzung)
        await _bis(lambda: audio.frames_ans_geraet == 300)
        await bridge.sende({"type": "wiedergabe", "aktiv": True})
        await _bis(lambda: audio._geraet_spielt)
        uhr[0] += 30.0  # das Geraet spielt, die Bridge schickt keine Frames
        assert audio.sekunden_seit_mic_frame() == 0.0
        assert audio.sekunden_seit_signal() == 0.0

        await bridge.sende({"type": "wiedergabe", "aktiv": False})
        await _bis(lambda: not audio.is_playing)
        uhr[0] += 4.0  # seit dem Ende der Wiedergabe: 4 s, unter MIC_TOT_S
        assert audio.sekunden_seit_mic_frame() == pytest.approx(4.0)
        assert audio.sekunden_seit_signal() == pytest.approx(4.0)

        await bridge.sende(LAUT)
        await _bis(lambda: audio.frames_vom_geraet == 2)
        uhr[0] += 1.0
        assert audio.sekunden_seit_signal() == pytest.approx(1.0)
        await audio.stop()


@pytest.mark.asyncio
async def test_geraet_weg_setzt_verloren_und_beendet_mic_frames():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        frames = []

        async def pumpe():
            async for f in audio.mic_frames():
                frames.append(f)

        task = asyncio.create_task(pumpe())
        await bridge.sende(LAUT)
        await _bis(lambda: len(frames) == 1)
        await bridge.geraet_weg()
        await asyncio.wait_for(audio.verloren.wait(), 2.0)
        await asyncio.wait_for(task, 2.0)  # der Iterator endet von selbst
        assert frames == [LAUT]
        await audio.stop()


@pytest.mark.asyncio
async def test_bridge_schliesst_setzt_verloren():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        await bridge._ws.close()
        await asyncio.wait_for(audio.verloren.wait(), 2.0)
        await audio.stop()


@pytest.mark.asyncio
async def test_restart_input_verbindet_neu():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        await asyncio.wait_for(bridge.verliehen.wait(), 2.0)
        bridge.verliehen.clear()
        # Wie der Wachhund: blockierend in einem Thread.
        await asyncio.to_thread(audio.restart_input)
        await asyncio.wait_for(bridge.verliehen.wait(), 2.0)
        assert audio.verbunden
        assert not audio.verloren.is_set()
        texte = bridge.texte()
        assert {"type": "zurueckgeben"} in texte  # die alte Verbindung wurde sauber beendet
        await bridge.sende(LAUT)
        assert await _erstes_frame(audio) == LAUT
        await audio.stop()


@pytest.mark.asyncio
async def test_restart_input_ohne_bridge_wirft_und_setzt_verloren():
    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
    # Server ist zu: der Neuaufbau muss scheitern, die Leitung gilt als verloren.
    with pytest.raises(VerleihFehler):
        await asyncio.to_thread(audio.restart_input)
    assert audio.verloren.is_set()
    with contextlib.suppress(Exception):
        await audio.stop()


@pytest.mark.asyncio
async def test_kaputte_frames_und_nachrichten_beenden_den_verleih_nicht(caplog):
    """Ungerader Mikrofon-Frame und Nicht-Objekt-JSON werden verworfen (#97)."""
    import logging

    async with FakeBridge() as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        await audio.start_output()
        audio.start_input()
        with caplog.at_level(logging.WARNING, logger="kitelefon.netz_audio"):
            await bridge.sende(b"\x00\x10\x00")  # 3 Bytes
            await bridge.sende("[1, 2]")
            await bridge.sende("42")
            for _ in range(250):
                await bridge.sende(b"\x01")
            await bridge.sende(LAUT)
            assert await _erstes_frame(audio) == LAUT

        assert not audio.verloren.is_set()
        assert audio.verbunden
        assert audio.frames_vom_geraet == 1
        warnungen = [r for r in caplog.records if "verworfen" in r.getMessage()]
        assert 1 <= len(warnungen) < 20, "Log wird nicht geflutet"
        await audio.stop()


# --- Abbruch waehrend des Leihens (#101) ---------------------------------------


@pytest.mark.asyncio
async def test_abbruch_beim_warten_auf_die_bridge_schliesst_die_verbindung():
    """Auflegen, waehrend die Antwort auf `verleihen` aussteht: die Bridge muss
    das Ende der Verbindung sehen, sonst bleibt das Geraet verliehen."""
    async with FakeBridge(stumm=True) as bridge:
        audio = NetzAudioIO(bridge.url, TOKEN)
        task = asyncio.create_task(audio.start_output())
        await asyncio.wait_for(bridge.angefragt.wait(), 2.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(bridge.geschlossen.wait(), 2.0)
        assert not audio.verbunden


class HandWs:
    """WebSocket von Hand: der Test bestimmt, wann send/recv/close fertig sind."""

    def __init__(self, *, send_haengt: bool = False, close_haengt: bool = False):
        self.send_haengt = send_haengt
        self.close_haengt = close_haengt
        self.sendet = asyncio.Event()
        self.wartet = asyncio.Event()
        self.schliesst = asyncio.Event()
        self.close_weiter = asyncio.Event()
        self.zu = False
        self.schliessversuche = 0
        self.antwort: asyncio.Future[str] = asyncio.get_running_loop().create_future()

    async def send(self, daten) -> None:
        self.sendet.set()
        if self.send_haengt:
            await asyncio.Event().wait()

    async def recv(self) -> str:
        self.wartet.set()
        return await self.antwort

    async def close(self) -> None:
        self.schliessversuche += 1
        self.schliesst.set()
        if self.close_haengt:
            await self.close_weiter.wait()
        self.zu = True


def _hand_audio(ws: HandWs) -> NetzAudioIO:
    async def verbinden(url, headers):
        return ws

    return NetzAudioIO("ws://bridge/verleih", TOKEN, verbinden=verbinden)


@pytest.mark.asyncio
async def test_abbruch_beim_senden_von_verleihen_schliesst():
    ws = HandWs(send_haengt=True)
    task = asyncio.create_task(_hand_audio(ws).start_output())
    await asyncio.wait_for(ws.sendet.wait(), 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.zu


@pytest.mark.asyncio
async def test_abbruch_nach_verliehen_aber_vor_dem_merken_schliesst():
    """Die Antwort ist da, der Task aber noch nicht wieder dran."""
    ws = HandWs()
    audio = _hand_audio(ws)
    task = asyncio.create_task(audio.start_output())
    await asyncio.wait_for(ws.wartet.wait(), 2.0)
    ws.antwort.set_result(json.dumps({"type": "verliehen"}))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.zu
    assert not audio.verbunden


@pytest.mark.asyncio
async def test_zweiter_abbruch_unterbricht_das_schliessen_nicht():
    """Beim Auflegen wird der Sitzungs-Task zweimal abgebrochen."""
    ws = HandWs(close_haengt=True)
    task = asyncio.create_task(_hand_audio(ws).start_output())
    await asyncio.wait_for(ws.wartet.wait(), 2.0)
    task.cancel()
    await asyncio.wait_for(ws.schliesst.wait(), 2.0)
    task.cancel()
    await asyncio.sleep(0.05)
    assert not task.done()
    ws.close_weiter.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.zu


@pytest.mark.asyncio
async def test_abbruch_erst_beim_schliessen_wird_weitergereicht():
    ws = HandWs(close_haengt=True)
    task = asyncio.create_task(_hand_audio(ws).start_output())
    await asyncio.wait_for(ws.wartet.wait(), 2.0)
    ws.antwort.set_result(json.dumps({"type": "besetzt", "grund": "Radio"}))
    await asyncio.wait_for(ws.schliesst.wait(), 2.0)
    task.cancel()
    await asyncio.sleep(0.05)
    ws.close_weiter.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.zu


@pytest.mark.asyncio
async def test_abbruch_beim_schliessen_schliesst_nicht_zweimal(monkeypatch):
    """Ein haengendes close darf die Frist nur einmal kosten."""
    monkeypatch.setattr(netz_audio, "ZURUECKGEBEN_TIMEOUT_S", 0.3)
    ws = HandWs(close_haengt=True)
    task = asyncio.create_task(_hand_audio(ws).start_output())
    await asyncio.wait_for(ws.wartet.wait(), 2.0)
    ws.antwort.set_result(json.dumps({"type": "besetzt", "grund": "Radio"}))
    await asyncio.wait_for(ws.schliesst.wait(), 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.schliessversuche == 1


async def _verliehen(ws: HandWs) -> NetzAudioIO:
    audio = _hand_audio(ws)
    ws.antwort.set_result(json.dumps({"type": "verliehen"}))
    await audio.start_output()
    return audio


@pytest.mark.asyncio
async def test_abbruch_beim_zurueckgeben_schliesst_trotzdem():
    ws = HandWs()
    audio = await _verliehen(ws)
    ws.send_haengt = True
    ws.sendet.clear()
    task = asyncio.create_task(audio.stop())
    await asyncio.wait_for(ws.sendet.wait(), 2.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert ws.zu


@pytest.mark.asyncio
async def test_abbruch_beim_beenden_der_tasks_kommt_durch_und_schliesst():
    ws = HandWs()
    audio = await _verliehen(ws)
    raeumt = asyncio.Event()
    weiter = asyncio.Event()

    async def zaeher_task():
        try:
            await asyncio.Event().wait()
        finally:
            raeumt.set()
            await weiter.wait()

    audio._sender.cancel()
    audio._sender = asyncio.create_task(zaeher_task())
    await asyncio.sleep(0)
    task = asyncio.create_task(audio.stop())
    await asyncio.wait_for(raeumt.wait(), 2.0)
    task.cancel()
    await asyncio.sleep(0.05)
    weiter.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2.0)
    assert ws.zu


@pytest.mark.asyncio
async def test_schweigende_gegenseite_wird_nach_der_frist_gekappt(monkeypatch):
    """Antwortet die Bridge nicht auf close, muss TCP trotzdem enden."""
    monkeypatch.setattr(netz_audio, "ZURUECKGEBEN_TIMEOUT_S", 0.3)
    ende = asyncio.Event()

    async def bediene(reader, writer):
        # WebSocket von Hand: Handshake beantworten, danach nur noch lesen.
        kopf = (await reader.readuntil(b"\r\n\r\n")).decode()
        schluessel = next(
            z.split(":", 1)[1].strip()
            for z in kopf.split("\r\n")
            if z.lower().startswith("sec-websocket-key:")
        )
        annahme = base64.b64encode(
            hashlib.sha1((schluessel + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
        ).decode()
        writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                f"Connection: Upgrade\r\nSec-WebSocket-Accept: {annahme}\r\n\r\n"
            ).encode()
        )
        antwort = json.dumps({"type": "besetzt", "grund": "Radio"}).encode()
        writer.write(bytes([0x81, len(antwort)]) + antwort)
        with contextlib.suppress(ConnectionError):
            while await reader.read(1024):
                pass
        ende.set()
        writer.close()

    server = await asyncio.start_server(bediene, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        with pytest.raises(GeraetBesetzt):
            await NetzAudioIO(f"ws://127.0.0.1:{port}/verleih", TOKEN).start_output()
        await asyncio.wait_for(ende.wait(), 2.0)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_device_name_goes_to_the_bridge_only_when_given():
    async with FakeBridge() as bridge:
        for name in (None, "kueche"):
            audio = NetzAudioIO(bridge.url, TOKEN, geraet=name)
            await audio.start_output()
            await audio.stop()
        assert bridge.anfragen == [
            {"type": "verleihen"},
            {"type": "verleihen", "geraet": "kueche"},
        ]
