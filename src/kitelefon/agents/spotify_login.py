"""Warns before a Spotify login runs out (#117).

Spotify ends a refresh token 180 days after the login, and a refresh does not
extend that
(https://developer.spotify.com/documentation/web-api/tutorials/refreshing-tokens).
The API does not tell the login date, so scripts/spotify_auth.py writes it to
spotify_logins.json, next to the token files: {"account": "YYYY-MM-DD"}.

In the last 14 days, the first successful music request of a day with an
account gets one German sentence appended to its `ack`. The same sentence is
also alone in `warnung`, for callers that build their own announcement and drop
`ack` (rundfunk, "music for the recipe"). Without a usable date there is no
warning and no error.
"""

from __future__ import annotations

import functools
import json
import logging
from contextvars import ContextVar
from datetime import date, timedelta
from pathlib import Path

log = logging.getLogger(__name__)

FILE_NAME = "spotify_logins.json"
LOGINS_PATH = Path(__file__).resolve().parents[3] / FILE_NAME
LIFETIME = timedelta(days=180)
WARN_AHEAD = timedelta(days=14)
_MONTHS = (
    "Januar Februar März April Mai Juni Juli August September Oktober November Dezember"
).split()

# The account that started playback during the current request.
_played: ContextVar[str | None] = ContextVar("spotify_played", default=None)
_warned: dict[str, date] = {}
_unusable_logged: set[str] = set()


def _today() -> date:
    return date.today()


def records_playback(play):
    """Decorator for the SpotifyAccount methods that start playback."""

    @functools.wraps(play)
    async def wrapper(account, *args, **kwargs):
        started = await play(account, *args, **kwargs)
        if started:
            _played.set(account.account)
        return started

    return wrapper


def warns_before_expiry(handler):
    """Decorator for the spotify_play handler: adds the warning to the result."""

    @functools.wraps(handler)
    async def wrapper(args: dict) -> dict:
        _played.set(None)
        result = await handler(args)
        account = _played.get()
        if result.get("ok") and account:
            sentence = _warning(account)
            if sentence:
                result = {**result, "ack": f"{result['ack']} {sentence}", "warnung": sentence}
        return result

    return wrapper


def _read() -> dict:
    data = json.loads(LOGINS_PATH.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("not a JSON object")
    return data


def _login_date(account: str) -> date | None:
    try:
        return date.fromisoformat(_read()[account])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if account not in _unusable_logged:
            _unusable_logged.add(account)
            log.info(
                "no Spotify login date for '%s' in %s, no expiry warning (%s)",
                account,
                LOGINS_PATH.name,
                type(exc).__name__,
            )
        return None


def _warning(account: str) -> str | None:
    login = _login_date(account)
    if login is None:
        return None
    today = _today()
    # A date older than the lifetime is stale: playback has just worked.
    if not LIFETIME - WARN_AHEAD <= today - login <= LIFETIME or _warned.get(account) == today:
        return None
    _warned[account] = today
    expiry = login + LIFETIME
    day = f"{expiry.day}. {_MONTHS[expiry.month - 1]}"
    log.warning("Spotify login for '%s' runs out on %s", account, expiry.isoformat())
    return (
        f"Übrigens: Die Spotify-Anmeldung für {account.capitalize()} läuft am {day} ab "
        f"und muss am Rechner neu eingerichtet werden."
    )


def record_login(account: str, path: Path) -> None:
    """Write today as the login date of `account`; other entries stay.

    An unreadable file is replaced. Raises OSError if it cannot be written.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a JSON object")
    except FileNotFoundError:
        data = {}
    except ValueError:
        log.warning("%s is unreadable and gets replaced; other dates in it are lost", path)
        data = {}
    data[account] = _today().isoformat()
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
