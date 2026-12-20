"""Der Franzoesischkurs ist optional (#18): ohne das Paket `sprachkurs` gibt es
Camille nicht. Die Tests schalten den Helfer um und brauchen das Paket nicht."""

import asyncio
import logging
from typing import Any

import pytest
from test_call_manager import FakeAudio, FakeDialer, FakeHookSwitch, FakeSession

from kitelefon import __main__ as haupt
from kitelefon import sprachkurs_call
from kitelefon.call_manager import CallManager
from kitelefon.hookswitch import HookEvent
from kitelefon.roles import ROLES, bote_rolle, get_role, rolle_nach_name, rolle_verfuegbar
from kitelefon.tasks import TaskQueue


@pytest.fixture
def ohne_kurs(monkeypatch):
    monkeypatch.setattr(sprachkurs_call, "sprachkurs_verfuegbar", lambda: False)


@pytest.fixture
def mit_kurs(monkeypatch):
    monkeypatch.setattr(sprachkurs_call, "sprachkurs_verfuegbar", lambda: True)


# --- der Helfer selbst ---


def test_helfer_fragt_find_spec_und_importiert_nicht(monkeypatch):
    gefragt = []

    def find_spec(name):
        gefragt.append(name)
        return None

    monkeypatch.setattr(sprachkurs_call.importlib.util, "find_spec", find_spec)
    assert sprachkurs_call.sprachkurs_verfuegbar() is False
    assert gefragt == ["sprachkurs"]
    monkeypatch.setattr(sprachkurs_call.importlib.util, "find_spec", lambda n: object())
    assert sprachkurs_call.sprachkurs_verfuegbar() is True


# --- Rollen ---


def test_ziffer_3_ohne_kurs_nicht_verfuegbar(ohne_kurs):
    assert rolle_verfuegbar(3) is False
    assert all(rolle_verfuegbar(d) for d in (1, 2, 4, 5, 6, 7, 8, 9))
    assert not rolle_verfuegbar(0) and not rolle_verfuegbar(10)


def test_ziffer_3_mit_kurs_verfuegbar(mit_kurs):
    assert rolle_verfuegbar(3) is True
    assert get_role(3)["name"] == "Camille"


def test_camille_nicht_als_figur_fuer_rueckruf_waehlbar(ohne_kurs):
    assert rolle_nach_name("Camille") is None
    rolle = bote_rolle("x", "y", basis="Camille")
    assert "Camille" not in rolle["name"]


def test_andere_figuren_nach_name_bleiben(ohne_kurs):
    assert rolle_nach_name("Hamburger") is not None


# --- Anruf: Ziffer 3 wie eine Ziffer ohne Figur ---


async def _waehle(tmp_path, digit):
    geoeffnet: list[Any] = []

    def open_session(role, on_audio, th):
        geoeffnet.append(role)
        return FakeSession()

    cm = CallManager(
        hookswitch=FakeHookSwitch([HookEvent.LIFTED, HookEvent.HUNG_UP], delay=0.05),
        dialer=FakeDialer(digit=digit),
        audio=FakeAudio(),
        open_session=open_session,
        queue=TaskQueue(tmp_path / "tasks.db"),
        ringback_repeats=1,
        ringback_tone_s=0.01,
        ringback_pause_s=0.01,
        dial_timeout_s=0.5,
    )
    await asyncio.wait_for(cm.run(), 5)
    return geoeffnet


async def test_waehlen_der_3_ohne_kurs_startet_keine_sitzung(tmp_path, ohne_kurs):
    assert await _waehle(tmp_path, 3) == []


async def test_waehlen_der_3_mit_kurs_startet_camille(tmp_path, mit_kurs):
    rollen = await _waehle(tmp_path, 3)
    assert [r["name"] for r in rollen] == ["Camille"]


async def test_waehlen_der_1_ohne_kurs_unveraendert(tmp_path, ohne_kurs):
    rollen = await _waehle(tmp_path, 1)
    assert [r["name"] for r in rollen] == [ROLES[0]["name"]]


# --- Start: Warnzeile, Spool ---


def test_start_meldet_fehlenden_kurs_als_warnung(ohne_kurs, caplog):
    with caplog.at_level(logging.WARNING, logger="kitelefon"):
        assert haupt._kurs_beim_start_melden() is False
    treffer = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(treffer) == 1
    assert "uv sync --group sprachkurs" in treffer[0].getMessage()


def test_start_mit_kurs_schweigt(mit_kurs, caplog):
    with caplog.at_level(logging.WARNING, logger="kitelefon"):
        assert haupt._kurs_beim_start_melden() is True
    assert not caplog.records


async def test_spool_ohne_kurs_wird_nicht_angefasst(ohne_kurs, monkeypatch):
    aufrufe = []
    monkeypatch.setattr(haupt, "spool_nachtragen", lambda *a: aufrufe.append(a))
    await haupt._kurs_spool_nachtragen(object(), object())
    assert aufrufe == []


async def test_spool_mit_kurs_wird_nachgetragen(mit_kurs, monkeypatch):
    aufrufe = []
    monkeypatch.setattr(haupt, "spool_nachtragen", lambda *a: aufrufe.append(a) or {})
    await haupt._kurs_spool_nachtragen("s", "q")
    assert aufrufe == [("s", "q")]


# --- das Paket wirklich da ---


def test_mit_installiertem_paket_ist_der_kurs_an():
    pytest.importorskip("sprachkurs", reason="Gruppe sprachkurs nicht installiert")
    assert sprachkurs_call.sprachkurs_verfuegbar() is True
    assert rolle_verfuegbar(3) is True
