"""Satzende-Erkennung (#58): Standard semantic_vad, Eagerness medium; ungueltige
Werte duerfen das Telefon nicht beim Start stoppen."""

import logging

import pytest

from kitelefon.config import Settings


def _settings(monkeypatch, **env):
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return Settings(_env_file=None)


def test_vad_defaults(monkeypatch, ohne_kitelefon_env):
    s = _settings(monkeypatch)
    assert s.vad_type == "semantic_vad"
    assert s.vad_eagerness == "medium"


def test_vad_aus_der_umgebung(monkeypatch, ohne_kitelefon_env):
    s = _settings(monkeypatch, KITELEFON_VAD_TYPE="server_vad", KITELEFON_VAD_EAGERNESS="High")
    assert s.vad_type == "server_vad"
    assert s.vad_eagerness == "high"


@pytest.mark.parametrize("wert", ["low", "medium", "high", "auto"])
def test_eagerness_erlaubte_werte(monkeypatch, ohne_kitelefon_env, wert):
    assert _settings(monkeypatch, KITELEFON_VAD_EAGERNESS=wert).vad_eagerness == wert


def test_ungueltige_eagerness_faellt_auf_vorgabe_und_warnt(monkeypatch, ohne_kitelefon_env, caplog):
    with caplog.at_level(logging.WARNING, logger="kitelefon.config"):
        s = _settings(monkeypatch, KITELEFON_VAD_EAGERNESS="schnell")
    assert s.vad_eagerness == "medium"
    assert "VAD_EAGERNESS" in caplog.text


def test_ungueltiger_vad_typ_faellt_auf_vorgabe_und_warnt(monkeypatch, ohne_kitelefon_env, caplog):
    with caplog.at_level(logging.WARNING, logger="kitelefon.config"):
        s = _settings(monkeypatch, KITELEFON_VAD_TYPE="magic")
    assert s.vad_type == "semantic_vad"
    assert "VAD_TYPE" in caplog.text
