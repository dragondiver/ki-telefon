"""spotify_play on the Mac (#121): third device next to the Evoke and the sound system.

Measured on 28.12.2026: the Mac is listed with type "Computer" while its Spotify
app is open, and missing while the app is closed.
"""

import json

import httpx
import pytest

from kitelefon.agents import spotify
from kitelefon.agents.spotify import SpotifyAccount, handle_spotify_play
from kitelefon.roles import SPOTIFY_SUFFIX
from kitelefon.tools import SPOTIFY_PLAY_TOOL_SCHEMA

EVOKE = {"id": "e1", "name": "Evoke Play", "type": "Speaker"}
MAC = {"id": "m1", "name": "MacBook Pro von Otto", "type": "Computer"}
WEB = {"id": "w1", "name": "Web Player (Chrome)", "type": "computer"}


@pytest.fixture(autouse=True)
def konten(monkeypatch, tmp_path):
    monkeypatch.setattr(spotify, "KNOWN_ACCOUNTS", ["otto", "paula"])
    monkeypatch.setattr(spotify, "_accounts", {})
    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "secret")
    monkeypatch.setattr(spotify, "REPO", tmp_path)
    monkeypatch.setattr(spotify, "SHORTCUTS_PATH", tmp_path / "playlists.json")
    monkeypatch.setattr(spotify, "_shortcuts_geprueft", True)
    monkeypatch.setattr(spotify, "VERIFY_WAIT", 0.0)
    # No name configured, whatever the machine running the tests has set.
    monkeypatch.setitem(spotify.GERAETE, "mac", spotify.MAC_BY_TYPE)

    async def tok(self, client):
        return "tok"

    monkeypatch.setattr(SpotifyAccount, "_access", tok)
    for name in ("otto", "paula"):
        (tmp_path / f"token_{name}.json").write_text('{"refresh_token": "r"}')


class Spotify:
    """Fake Web API: a device list and a player that accepts what was PUT."""

    def __init__(self, monkeypatch, devices, *, playlist=True, accepts=True):
        self.devices = devices
        self.playlist = playlist
        self.accepts = accepts
        self.puts: list[tuple[str, dict]] = []
        transport = httpx.MockTransport(self.handle)
        real = httpx.AsyncClient
        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(transport=transport))

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/me/player/devices"):
            return httpx.Response(200, json={"devices": self.devices})
        if path.endswith("/me/playlists"):
            items = [{"name": "Mixtape", "uri": "spotify:playlist:m"}] if self.playlist else []
            return httpx.Response(200, json={"items": items})
        if path.endswith("/search"):
            if request.url.params["type"] == "artist":
                items = [{"uri": "spotify:artist:f", "name": "Fleetwood Mac"}]
                return httpx.Response(200, json={"artists": {"items": items}})
            track = {
                "uri": "spotify:track:d",
                "name": "Dreams",
                "artists": [{"name": "Fleetwood Mac"}],
            }
            return httpx.Response(200, json={"tracks": {"items": [track]}})
        if request.method == "PUT":
            self.puts.append((request.url.params["device_id"], json.loads(request.content)))
            return httpx.Response(204)
        if not self.puts or not self.accepts:
            return httpx.Response(204)
        body = self.puts[-1][1]
        return httpx.Response(
            200,
            json={
                "context": {"uri": body.get("context_uri")},
                "item": {"uri": (body.get("uris") or [None])[0]},
            },
        )


KINDS = {
    "track": {"playlist": "Dreams Fleetwood Mac", "kind": "track"},
    "artist": {"playlist": "Fleetwood Mac", "kind": "artist"},
    "playlist": {"playlist": "Mixtape", "wer": "Otto"},
    "playlist_unknown_caller": {"playlist": "Mixtape"},
    "mix": {
        "playlist": "Siebziger",
        "kind": "mix",
        "titel": [{"titel": "Dreams", "kuenstler": "Fleetwood Mac"}],
    },
}


@pytest.mark.parametrize("kind", KINDS)
async def test_mac_is_found_by_type_and_named_in_the_answer(monkeypatch, kind):
    api = Spotify(monkeypatch, [EVOKE, MAC], playlist=kind.startswith("playlist"))
    if kind == "playlist_unknown_caller":
        monkeypatch.setattr(spotify, "KNOWN_ACCOUNTS", ["otto"])

    result = await handle_spotify_play({**KINDS[kind], "geraet": "mac"})

    assert result["ok"] is True, result
    assert [p[0] for p in api.puts] == ["m1"]
    assert "auf dem Mac" in result["ack"] and "Evoke" not in result["ack"]


@pytest.mark.parametrize("kind", KINDS)
async def test_mac_missing_asks_to_open_the_app(monkeypatch, kind):
    api = Spotify(monkeypatch, [EVOKE], playlist=kind.startswith("playlist"))

    result = await handle_spotify_play({**KINDS[kind], "geraet": "mac", "wer": "Otto"})

    assert result["ok"] is False
    assert "Spotify-App geöffnet" in result["ack"] and "Mac" in result["ack"]
    assert "iPhone" not in result["ack"]
    assert api.puts == []


@pytest.mark.parametrize("kind", [*KINDS, "playlist_falls_back_to_track"])
async def test_several_computers_are_named_and_none_is_chosen(monkeypatch, kind):
    api = Spotify(monkeypatch, [EVOKE, MAC, WEB], playlist=kind == "playlist")
    args = KINDS.get(kind, {"playlist": "Dreams", "wer": "Otto"})
    if kind == "playlist_unknown_caller":
        api.playlist = True
        monkeypatch.setattr(spotify, "KNOWN_ACCOUNTS", ["otto"])

    result = await handle_spotify_play({**args, "geraet": "mac"})

    assert result["ok"] is False
    assert MAC["name"] in result["ack"] and WEB["name"] in result["ack"]
    assert api.puts == []


async def test_configured_name_picks_one_of_several_computers(monkeypatch):
    api = Spotify(monkeypatch, [EVOKE, WEB, MAC])
    monkeypatch.setitem(spotify.GERAETE, "mac", "macbook")

    result = await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": "mac"})

    assert result["ok"] is True
    assert [p[0] for p in api.puts] == ["m1"]
    assert "auf dem Mac" in result["ack"]


async def test_configured_name_does_not_fall_back_to_the_type(monkeypatch):
    api = Spotify(monkeypatch, [EVOKE, WEB])
    monkeypatch.setitem(spotify.GERAETE, "mac", "macbook")

    result = await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": "mac"})

    assert result["ok"] is False and "Spotify-App" in result["ack"]
    assert api.puts == []


@pytest.mark.parametrize("name", [spotify.MAC_BY_TYPE, "MacBook"])
async def test_rejected_playback_names_the_mac(monkeypatch, name):
    Spotify(monkeypatch, [EVOKE, MAC], accepts=False)
    monkeypatch.setitem(spotify.GERAETE, "mac", name)

    result = await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": "mac"})

    assert result["ok"] is False
    assert "der Mac spielt sie nicht" in result["ack"]


@pytest.mark.parametrize("geraet", [None, "evoke"])
async def test_evoke_stays_the_default_with_a_mac_in_the_list(monkeypatch, geraet):
    api = Spotify(monkeypatch, [MAC, EVOKE])

    result = await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": geraet})

    assert result["ok"] is True
    assert [p[0] for p in api.puts] == ["e1"]


async def test_daylist_on_the_mac_does_not_deny_the_app(monkeypatch):
    result = await handle_spotify_play({"playlist": "Daylist", "geraet": "mac"})

    assert "nicht übers Telefon" in result["ack"]


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Fleetwood Mac", "Fleetwood Mac"),
        ("Mac Miller", "Mac Miller"),
        ("Fleetwood Mac auf dem Mac", "Fleetwood Mac"),
        ("Mac Miller auf meinem MacBook", "Mac Miller"),
        ("Fleetwood Mac auf meinem Mac Book Pro", "Fleetwood Mac"),
        ("Queen auf meinem Rechner", "Queen"),
        ("Queen auf meinem Computer", "Queen"),
        ("Queen am Mac", "Queen"),
        ("Queen an meinem Rechner", "Queen"),
        ("queen auf dem mac", "queen"),
        ("Queen AUF MEINEM MACBOOK", "Queen"),
        ("Am Computer", "Am Computer"),
        ("Allein am Rechner", "Allein am Rechner"),
        ("Return of the Mac", "Return of the Mac"),
        ("Computer Love", "Computer Love"),
    ],
)
def test_only_the_place_is_removed_from_the_query(raw, expected):
    assert spotify._ohne_geraetenamen(raw, "mac") == expected


def test_mix_titles_and_artists_lose_the_place_only():
    wishes, dropped = spotify._mix_wuensche(
        [
            {"titel": "Dreams auf dem Mac", "kuenstler": "Fleetwood Mac"},
            {"titel": "Good News", "kuenstler": "Mac Miller auf meinem MacBook"},
        ],
        "mac",
    )

    assert wishes == [("Dreams", "Fleetwood Mac"), ("Good News", "Mac Miller")]
    assert dropped == []


def test_schema_and_prompt_offer_the_mac():
    geraet = SPOTIFY_PLAY_TOOL_SCHEMA["parameters"]["properties"]["geraet"]
    assert "mac" in geraet["enum"]
    assert "geraet='mac'" in SPOTIFY_SUFFIX


@pytest.mark.parametrize("title", ["Am Computer", "Allein am Rechner", "Liebe auf dem Computer"])
@pytest.mark.parametrize("kind", ["track", "mix"])
@pytest.mark.parametrize("geraet", ["evoke", "anlage"])
async def test_other_speakers_keep_titles_with_a_computer_in_them(monkeypatch, geraet, kind, title):
    searched: list[str] = []

    async def search_tracks(self, client, query):
        searched.append(query)
        return [{"uri": "spotify:track:g", "name": title, "artists": [{"name": "Grebe"}]}]

    monkeypatch.setattr(SpotifyAccount, "search_tracks", search_tracks)
    speaker = {"id": "s1", "name": spotify.GERAETE[geraet], "type": "Speaker"}
    api = Spotify(monkeypatch, [speaker])
    args = {"playlist": title, "kind": kind, "geraet": geraet}
    if kind == "mix":
        args["titel"] = [{"titel": title, "kuenstler": "Grebe"}]

    result = await handle_spotify_play(args)

    assert result["ok"] is True, result
    assert searched == [title if kind == "track" else f"{title} Grebe"]
    assert [p[0] for p in api.puts] == ["s1"]


async def test_device_without_type_is_not_a_computer(monkeypatch):
    api = Spotify(monkeypatch, [{"id": "x1", "name": "Unknown"}, MAC])

    result = await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": "mac"})

    assert result["ok"] is True
    assert [p[0] for p in api.puts] == ["m1"]


@pytest.mark.parametrize("configured", ["", "   "])
async def test_blank_mac_name_means_by_type(monkeypatch, configured):
    api = Spotify(monkeypatch, [EVOKE, MAC])
    monkeypatch.setitem(spotify.GERAETE, "mac", spotify._mac_geraet(configured))

    result = await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": "mac"})

    assert result["ok"] is True
    assert [p[0] for p in api.puts] == ["m1"]


async def test_empty_speaker_name_does_not_pick_the_computer(monkeypatch):
    api = Spotify(monkeypatch, [MAC, EVOKE])
    monkeypatch.setitem(spotify.GERAETE, "anlage", "")

    result = await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": "anlage"})

    assert result["ok"] is False
    assert api.puts == []


async def test_unknown_playlist_with_the_mac_missing_reports_the_mac(monkeypatch):
    Spotify(monkeypatch, [EVOKE], playlist=False)

    result = await handle_spotify_play({"playlist": "Dreams", "wer": "Otto", "geraet": "mac"})

    assert result["ok"] is False
    assert "Spotify-App geöffnet" in result["ack"]


async def test_log_names_the_computers_without_ids(monkeypatch, caplog):
    Spotify(monkeypatch, [MAC, WEB])

    await handle_spotify_play({"playlist": "Mixtape", "wer": "Otto", "geraet": "mac"})

    assert MAC["name"] in caplog.text
    assert "'m1'" not in caplog.text
