"""Warning before a Spotify login runs out (#117): 180 days, the last 14 announced."""

import importlib.util
import json
import logging
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest

from kitelefon.agents import spotify, spotify_login
from kitelefon.agents.spotify import SpotifyAccount, handle_spotify_play

LOGIN = date(2026, 9, 16)
EVOKE = {"id": "e", "name": "Evoke Play", "type": "Speaker"}
SENTENCE = (
    "Übrigens: Die Spotify-Anmeldung für Otto läuft am 15. März ab "
    "und muss am Rechner neu eingerichtet werden."
)
WISH = {"playlist": "Mixtape", "wer": "Otto"}


class Clock:
    day = 170

    def __call__(self) -> date:
        return LOGIN + timedelta(days=self.day)


@pytest.fixture(autouse=True)
def clock(monkeypatch, tmp_path):
    clock = Clock()
    monkeypatch.setattr(spotify_login, "_today", clock)
    monkeypatch.setattr(spotify_login, "_warned", {})
    monkeypatch.setattr(spotify_login, "_unusable_logged", set())
    monkeypatch.setattr(spotify_login, "LOGINS_PATH", tmp_path / "spotify_logins.json")
    monkeypatch.setattr(spotify, "KNOWN_ACCOUNTS", ["otto", "paula"])
    monkeypatch.setattr(spotify, "_accounts", {})
    monkeypatch.setattr(spotify, "REPO", tmp_path)
    monkeypatch.setattr(spotify, "SHORTCUTS_PATH", tmp_path / "playlists.json")
    monkeypatch.setattr(spotify, "_shortcuts_geprueft", True)
    monkeypatch.setattr(spotify, "VERIFY_WAIT", 0.0)

    async def token(self, client):
        return "tok"

    monkeypatch.setattr(SpotifyAccount, "_access", token)
    for name in ("otto", "paula"):
        (tmp_path / f"token_{name}.json").write_text('{"refresh_token": "r"}')
    _fake_api(monkeypatch)
    return clock


def _fake_api(monkeypatch) -> None:
    """One Evoke, one playlist, one track; the player shows what was PUT."""
    puts: list[dict] = []

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/me/player/devices"):
            return httpx.Response(200, json={"devices": [EVOKE]})
        if path.endswith("/me/playlists"):
            items = [{"name": "Mixtape", "uri": "spotify:playlist:m"}]
            return httpx.Response(200, json={"items": items})
        if path.endswith("/search"):
            track = {
                "uri": "spotify:track:d",
                "name": "Dreams",
                "artists": [{"name": "Fleetwood Mac"}],
            }
            return httpx.Response(200, json={"tracks": {"items": [track]}})
        if request.method == "PUT":
            puts.append(json.loads(request.content))
            return httpx.Response(204)
        if not puts:
            return httpx.Response(204)
        return httpx.Response(
            200,
            json={
                "context": {"uri": puts[-1].get("context_uri")},
                "item": {"uri": (puts[-1].get("uris") or [None])[0]},
            },
        )

    real = httpx.AsyncClient
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(transport=transport))


def _logins(content: str) -> None:
    spotify_login.LOGINS_PATH.write_text(content, encoding="utf-8")


@pytest.mark.parametrize(
    "day, warns", [(0, False), (165, False), (166, True), (180, True), (181, False), (400, False)]
)
async def test_warns_only_in_the_last_14_days(clock, day, warns):
    _logins(json.dumps({"otto": LOGIN.isoformat()}))
    clock.day = day

    result = await handle_spotify_play(WISH)

    assert result["ok"] is True
    assert result["ack"].startswith("Spiele Mixtape für Otto")
    assert result["ack"].endswith(SENTENCE) is warns
    assert ("Übrigens" in result["ack"]) is warns
    assert result.get("warnung") == (SENTENCE if warns else None)
    assert ("warnung" in result) is warns


async def test_warns_once_a_day_per_account_and_logs_it(clock, caplog):
    _logins(json.dumps({"otto": LOGIN.isoformat(), "paula": LOGIN.isoformat()}))

    first = await handle_spotify_play(WISH)
    second = await handle_spotify_play(WISH)
    other = await handle_spotify_play({**WISH, "wer": "Paula", "kind": "playlist"})

    assert "Otto" in first["ack"] and "Übrigens" in first["ack"]
    assert "Übrigens" not in second["ack"] and "warnung" not in second
    assert "Anmeldung für Paula" in other["ack"]
    warnings = [r for r in caplog.records if r.name == spotify_login.__name__]
    assert [r.levelno for r in warnings] == [logging.WARNING, logging.WARNING]

    clock.day += 1
    assert "Übrigens" in (await handle_spotify_play(WISH))["ack"]


@pytest.mark.parametrize(
    "args",
    [
        {"playlist": "Dreams", "kind": "track"},
        {"playlist": "Dreams", "kind": "track", "wer": "Otto"},
        {
            "playlist": "Siebziger",
            "kind": "mix",
            "titel": [{"titel": "Dreams", "kuenstler": "Fleetwood Mac"}],
        },
        {"playlist": "Mixtape"},
    ],
    ids=["track_unknown_caller", "track", "mix", "playlist_unknown_caller"],
)
async def test_every_kind_of_wish_names_the_account_that_played(monkeypatch, args):
    monkeypatch.setattr(spotify, "KNOWN_ACCOUNTS", ["otto"])
    _logins(json.dumps({"otto": LOGIN.isoformat()}))

    result = await handle_spotify_play(args)

    assert result["ok"] is True
    assert result["ack"].endswith(SENTENCE)


async def test_a_failed_wish_does_not_use_up_the_day(monkeypatch):
    _logins(json.dumps({"otto": LOGIN.isoformat()}))

    failed = await handle_spotify_play({**WISH, "geraet": "anlage"})

    assert failed["ok"] is False and "Übrigens" not in failed["ack"]
    assert "Übrigens" in (await handle_spotify_play(WISH))["ack"]


@pytest.mark.parametrize(
    "content",
    [
        None,
        "{",
        "[]",
        "{}",
        '{"paula": "2026-09-16"}',
        '{"otto": "gestern"}',
        '{"otto": 7}',
    ],
    ids=["missing", "broken", "list", "empty", "other_account", "no_date", "number"],
)
async def test_without_a_usable_date_there_is_one_log_line_per_account(content, caplog):
    if content is not None:
        _logins(content)
    caplog.set_level(logging.DEBUG, logger=spotify_login.__name__)

    first = await handle_spotify_play(WISH)
    second = await handle_spotify_play(WISH)

    for result in (first, second):
        assert result["ok"] is True and "Übrigens" not in result["ack"]
        assert "warnung" not in result
    lines = [r for r in caplog.records if r.name == spotify_login.__name__]
    assert [r.levelno for r in lines] == [logging.INFO]


async def test_each_account_without_a_date_is_logged_once(caplog):
    caplog.set_level(logging.DEBUG, logger=spotify_login.__name__)

    for wer in ("Otto", "Paula", "Otto", "Paula"):
        await handle_spotify_play({**WISH, "wer": wer, "kind": "track", "playlist": "Dreams"})

    lines = [r.getMessage() for r in caplog.records if r.name == spotify_login.__name__]
    assert len(lines) == 2
    assert "'otto'" in lines[0] and "'paula'" in lines[1]


# --- scripts/spotify_auth.py ---------------------------------------------


@pytest.fixture
def auth(monkeypatch, tmp_path):
    """The auth script with browser and Spotify faked, writing to tmp_path."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "spotify_auth.py"
    spec = importlib.util.spec_from_file_location("spotify_auth", path)
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    class Tokens:
        def raise_for_status(self):
            pass

        def json(self):
            return {"refresh_token": "r2"}

    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
    monkeypatch.setattr(script, "__file__", str(tmp_path / "scripts" / "spotify_auth.py"))
    monkeypatch.setattr(script, "_wait_for_code", lambda state: "code")
    monkeypatch.setattr(script.webbrowser, "open", lambda url: True)
    monkeypatch.setattr(script.requests, "post", lambda *a, **kw: Tokens())
    return script


def _saved(tmp_path) -> dict:
    return json.loads((tmp_path / "spotify_logins.json").read_text())


@pytest.mark.parametrize(
    "before, after",
    [
        (None, {}),
        ('{"paula": "2026-01-02", "otto": "2026-03-04"}', {"paula": "2026-01-02"}),
        ("{", {}),
        ("[1]", {}),
    ],
    ids=["no_file", "keeps_others", "broken", "not_an_object"],
)
def test_auth_script_records_the_login_date(auth, clock, tmp_path, before, after):
    if before is not None:
        _logins(before)
    clock.day = 0

    auth.authorize("otto")

    assert _saved(tmp_path) == {**after, "otto": "2026-09-16"}


def test_auth_script_keeps_the_login_when_the_date_cannot_be_written(auth, tmp_path, capsys):
    (tmp_path / "spotify_logins.json").mkdir()

    auth.authorize("otto")

    assert json.loads((tmp_path / "token_otto.json").read_text())["refresh_token"] == "r2"
    assert "nicht gespeichert" in capsys.readouterr().out
