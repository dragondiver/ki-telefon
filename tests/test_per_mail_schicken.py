"""per_mail_schicken: ein Text aus dem Gespraech per Mail (#59).

Verschickt wird nie vom Telefon: die Queue legt eine fertige Aufgabe an, den
Versand macht der Zusteller des Heim-Agenten.
"""

import json

import pytest

from kitelefon import tasks as tasks_mod
from kitelefon.tasks import RemoteTaskQueue, TaskQueue
from kitelefon.tools import (
    ALL_TOOL_SCHEMAS,
    PER_MAIL_SCHICKEN_TOOL_SCHEMA,
    handle_per_mail_schicken,
)


class _Merker:
    def __init__(self, id_=77):
        self.id_ = id_
        self.gesehen: list[tuple[str, str, str]] = []

    def mail_aus_gespraech(self, betreff, text, an):
        self.gesehen.append((betreff, text, an))
        return self.id_


@pytest.fixture
def erlaubt(monkeypatch):
    monkeypatch.setattr("kitelefon.personen.EMPFAENGER", ["florian", "paula"])
    monkeypatch.setattr("kitelefon.personen.ERLAUBTE_ADRESSEN", ["ok@example.com"])


def test_schema():
    s = PER_MAIL_SCHICKEN_TOOL_SCHEMA
    assert s["type"] == "function" and s["name"] == "per_mail_schicken"
    assert set(s["parameters"]["properties"]) == {"an", "betreff", "text"}
    assert set(s["parameters"]["required"]) == {"betreff", "text"}
    assert s in ALL_TOOL_SCHEMAS
    assert "kommt per Mail" in s["description"]


def test_unbekannte_adresse_wird_abgelehnt(erlaubt):
    q = _Merker()
    out = handle_per_mail_schicken({"an": "fremd@example.org", "betreff": "B", "text": "T"}, q)
    assert out["ok"] is False
    assert q.gesehen == []


def test_leerer_betreff_oder_text_wird_abgelehnt(erlaubt):
    q = _Merker()
    assert handle_per_mail_schicken({"betreff": " ", "text": "T"}, q)["ok"] is False
    assert handle_per_mail_schicken({"betreff": "B", "text": ""}, q)["ok"] is False
    assert q.gesehen == []


def test_gelistete_adresse_und_leeres_ziel(erlaubt):
    q = _Merker()
    assert handle_per_mail_schicken({"an": " OK@Example.com ", "betreff": "B", "text": "T"}, q)[
        "ok"
    ]
    out = handle_per_mail_schicken({"betreff": "B2", "text": "T2"}, q)
    assert out["ok"] is True and out["task_id"] == 77
    assert q.gesehen == [("B", "T", "ok@example.com"), ("B2", "T2", "")]
    assert "kommt per Mail" in out["ack"]


def test_queue_ohne_erfolg_wird_nicht_versprochen(erlaubt):
    q = _Merker(id_=None)
    out = handle_per_mail_schicken({"an": "florian", "betreff": "B", "text": "T"}, q)
    assert out["ok"] is False and "ehrlich" in out["error"]


def test_sqlite_puffer_lehnt_ehrlich_ab(tmp_path, erlaubt):
    q = TaskQueue(tmp_path / "tasks.db")
    assert q.mail_aus_gespraech("B", "T", "florian") is None
    out = handle_per_mail_schicken({"an": "florian", "betreff": "B", "text": "T"}, q)
    assert out["ok"] is False


class _Zeile:
    def __init__(self, row):
        self._row = row

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, captured):
        self._captured = captured

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self._captured.append((sql, params))
        return _Zeile((42,))

    def commit(self):
        pass


def test_remote_legt_fertige_aufgabe_zum_zustellen_an(monkeypatch, tmp_path):
    captured: list = []
    monkeypatch.setattr(tasks_mod.psycopg, "connect", lambda *a, **kw: _FakeConn(captured))
    q = RemoteTaskQueue("postgresql://x", fallback=TaskQueue(tmp_path / "f.db"))
    assert q.mail_aus_gespraech("Einkauf", "Milch, Brot", "florian") == 42
    sql, params = captured[0]
    # Schon fertig, damit der Worker (claimt nur 'queued') sie nie anfasst;
    # delivered_at bleibt NULL, damit der Zusteller sie findet.
    assert "'done'" in sql and "'email'" in sql
    assert "delivered_at" not in sql
    assert params[0] == "telefon-ki"
    assert params[1] == "Einkauf"  # description = Betreff
    assert params[2] == "florian"  # deliver_to
    assert json.loads(params[3]) == {"quelle": "per_mail_schicken"}
    assert params[4] == "Milch, Brot"  # result = Text


def test_remote_ohne_datenbank_wirft_nicht(monkeypatch, tmp_path):
    def kaputt(*a, **kw):
        raise OSError("keine Verbindung")

    monkeypatch.setattr(tasks_mod.psycopg, "connect", kaputt)
    q = RemoteTaskQueue("postgresql://x", fallback=TaskQueue(tmp_path / "f.db"))
    assert q.mail_aus_gespraech("B", "T", "") is None


@pytest.mark.parametrize("laenge,ok", [(199, True), (200, True), (201, False)])
def test_betreff_laengengrenze(erlaubt, laenge, ok):
    q = _Merker()
    out = handle_per_mail_schicken({"betreff": "b" * laenge, "text": "T"}, q)
    assert out["ok"] is ok
    assert len(q.gesehen) == (1 if ok else 0)


@pytest.mark.parametrize("laenge,ok", [(20_000, True), (20_001, False)])
def test_text_laengengrenze(erlaubt, laenge, ok):
    q = _Merker()
    out = handle_per_mail_schicken({"betreff": "B", "text": "t" * laenge}, q)
    assert out["ok"] is ok
    assert len(q.gesehen) == (1 if ok else 0)


def test_fehler_beim_anlegen_loggt_keinen_betreff(monkeypatch, tmp_path, caplog):
    import logging

    def kaputt(*a, **kw):
        raise RuntimeError("DETAIL: Failing row contains (GEHEIMBETREFF, GEHEIMTEXT)")

    monkeypatch.setattr(tasks_mod.psycopg, "connect", kaputt)
    q = RemoteTaskQueue("postgresql://x", fallback=TaskQueue(tmp_path / "f.db"))
    with caplog.at_level(logging.INFO):
        assert q.mail_aus_gespraech("GEHEIMBETREFF", "GEHEIMTEXT", "") is None
        assert (
            TaskQueue(tmp_path / "g.db").mail_aus_gespraech("GEHEIMBETREFF", "GEHEIMTEXT", "")
            is None
        )
    assert "GEHEIM" not in caplog.text
    assert "RuntimeError" in caplog.text
