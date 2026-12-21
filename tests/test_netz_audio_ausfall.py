# ruff: noqa: F811
"""Netz-Audio: Mikrofonframes bleiben aus, die Bridge haelt das Geraet noch (#92).

Am 21.12.2026 (M5, Messung am Geraet) startete der Mikro-Wachhund beim
Netz-Backend wie beim Hoerer einen "Neustart". Der lieh dasselbe tote Geraet
neu, weil die Bridge es erst nach rund 40 s Ping-Timeout loslaesst, und
spielte nach zwei Versuchen die Ansage aufs tote Geraet. Jetzt geht der
Anruf beim ersten Erkennen an den Hoerer, ohne neu zu leihen.
"""

import asyncio

import pytest
from test_audio_umschalten import (
    _anrufen,
    _auflegen,
    _bis,
    im_gespraech,  # noqa: F401
)
from test_netz_audio import TOKEN, FakeBridge

from kitelefon import netz_audio
from kitelefon.call_manager import CallManager, CallState
from kitelefon.netz_audio import NetzAudioIO


class ZaehlendeBridge(FakeBridge):
    """Wie FakeBridge, zaehlt aber die `verleihen`-Anfragen."""

    def __init__(self):
        super().__init__()
        self.verleihen_anzahl = 0

    async def _handler(self, ws):
        self.verleihen_anzahl += 1
        await super()._handler(ws)


@pytest.fixture
def schneller_wachhund(monkeypatch):
    """Schwellen verkuerzen, die Logik bleibt dieselbe (Standardwerte sind Kwdefaults)."""
    monkeypatch.setattr(
        CallManager._mikro_wachhund_lauf,
        "__kwdefaults__",
        {"pruef_s": 0.02, "tot_s": 0.15, "still_s": 20.0, "netz": False},
    )


@pytest.mark.asyncio
async def test_netz_ohne_frames_geht_sofort_in_den_hoerer(im_gespraech, schneller_wachhund, caplog):
    r = im_gespraech
    async with ZaehlendeBridge() as bridge:
        lauf = await _anrufen(r)
        session = r.sessions[0]
        netz = NetzAudioIO(bridge.url, TOKEN)
        await r.cm.audio_umschalten(netz)
        await asyncio.wait_for(bridge.verliehen.wait(), 2.0)
        # Die Bridge bleibt verbunden und schickt nie ein Mikrofonframe.

        await _bis(lambda: r.cm._audio is r.hoerer)
        await asyncio.wait_for(bridge.geschlossen.wait(), 2.0)

        assert r.cm.state is CallState.IN_CALL
        assert not session.closed, "die OpenAI-Sitzung laeuft weiter"
        assert bridge.verleihen_anzahl == 1, "kein zweites Leihen"
        assert {"type": "zurueckgeben"} in bridge.texte(), "Geraet zurueckgegeben"
        assert bridge.audio() == b"", "keine Ansage aufs tote Geraet"
        assert not netz.verbunden
        assert "kein Neuleihen" in caplog.text
        assert "Netz-Audio verloren" in caplog.text

        # Das Hoerermikrofon erreicht die Sitzung.
        r.hoerer.frames.put_nowait(b"hoerer-nach-ausfall")
        await _bis(lambda: session.frames == [b"hoerer-nach-ausfall"])

        # Auch nach laengerer Zeit kein neuer Leihversuch.
        await asyncio.sleep(0.4)
        assert bridge.verleihen_anzahl == 1
        await _auflegen(r, lauf)


@pytest.mark.asyncio
async def test_bridge_antwortet_nicht_beim_zurueckgeben(
    im_gespraech, schneller_wachhund, monkeypatch
):
    """Haengt die Verbindung, ist der Wechsel trotzdem nach der Frist durch."""
    monkeypatch.setattr(netz_audio, "ZURUECKGEBEN_TIMEOUT_S", 0.1)
    r = im_gespraech
    async with ZaehlendeBridge() as bridge:
        lauf = await _anrufen(r)
        session = r.sessions[0]
        netz = NetzAudioIO(bridge.url, TOKEN)
        await r.cm.audio_umschalten(netz)
        await asyncio.wait_for(bridge.verliehen.wait(), 2.0)
        ws = netz._ws

        async def haengt(*_args, **_kwargs):
            await asyncio.sleep(3600)

        ws.send = haengt
        ws.close = haengt

        await _bis(lambda: r.cm._audio is r.hoerer)
        assert not netz.verbunden
        assert netz._leser is None and netz._sender is None
        assert not session.closed
        r.hoerer.frames.put_nowait(b"weiter")
        await _bis(lambda: session.frames == [b"weiter"])
        await _auflegen(r, lauf)


@pytest.mark.asyncio
async def test_waehrend_der_wiedergabe_kein_wechsel(im_gespraech, schneller_wachhund):
    """Spielt das Geraet, schickt die Bridge absichtlich keine Frames (Halbduplex)."""
    r = im_gespraech
    async with ZaehlendeBridge() as bridge:
        lauf = await _anrufen(r)
        netz = NetzAudioIO(bridge.url, TOKEN)
        await r.cm.audio_umschalten(netz)
        await asyncio.wait_for(bridge.verliehen.wait(), 2.0)

        await bridge.sende({"type": "wiedergabe", "aktiv": True})
        await asyncio.sleep(0.6)  # viel laenger als tot_s (0.15 s)
        assert r.cm._audio is netz, "waehrend der Wiedergabe bleibt es beim Geraet"
        assert bridge.verleihen_anzahl == 1

        # Die Wiedergabe endet, es kommen keine Frames: jetzt zaehlt es als tot.
        await bridge.sende({"type": "wiedergabe", "aktiv": False})
        await _bis(lambda: r.cm._audio is r.hoerer)
        await _auflegen(r, lauf)


@pytest.mark.asyncio
async def test_fliessende_frames_halten_das_netz_geraet(im_gespraech, schneller_wachhund):
    r = im_gespraech
    async with ZaehlendeBridge() as bridge:
        lauf = await _anrufen(r)
        session = r.sessions[0]
        netz = NetzAudioIO(bridge.url, TOKEN)
        await r.cm.audio_umschalten(netz)
        await asyncio.wait_for(bridge.verliehen.wait(), 2.0)
        laut = b"\x00\x10" * 1440
        for _ in range(30):
            await bridge.sende(laut)
            await asyncio.sleep(0.02)
        assert r.cm._audio is netz
        assert len(session.frames) == 30
        await _auflegen(r, lauf)
