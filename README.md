# kitelefon

[Deutsche Version](README.de.md)

Photos, wiring diagram and build log are on the
[project page](https://dragondiver.github.io/ki-telefon/projekt/) (German and English).

Posts about the project on the blog: <https://fhuber.com/en/#p-ki-telefon> (English), <https://fhuber.com/#p-ki-telefon> (German).

An old analog desk telephone becomes a talking household assistant.
Lift the handset, dial a role, talk. The voice on the other end understands
what you want and does it: play music, keep the shopping list, suggest
recipes, note tasks for later.

The idea comes from the Make magazine project "KI-Telefon" (issue 2/26).
This code is an independent implementation and goes further, to an agentic path.

Issues and pull requests are welcome, in English or in German.

## For readers outside this household

This project was built for one household. Some parts need other systems of the
author. This list says what runs without them and what does not.

Language: the prompts, the voices and the speech transcription are German by default.
Role 8 speaks English and role 3 speaks French. All other roles speak German.
The transcription is set to German for every role except 3 and 8
(`transkriptions_einstellung` in `src/kitelefon/realtime.py`).
The files in `docs/` and the identifiers in `src/` are in German. Existing comments
in `src/` are in German, new ones are in English. The existing German texts are not
translated. A glossary of the German terms is at the end of this file.

What runs without any other system of the author:

- The core call loop: handset, dial, OpenAI Realtime API, roles 1, 2 and 4 to 9.
  You need Python 3.11 or newer and an `OPENAI_API_KEY`. On a Mac, the space bar
  is the handset and the keys 1 to 9 are the dial. No Pi and no hardware are required.
- Weather (`get_weather`, Open-Meteo, no key). You need an `ANTHROPIC_API_KEY` for recipes,
  web search and role memory.
- Spotify with your own Spotify app and your own Connect speaker (`SPOTIFY_*`).
- The tool service (`KITELEFON_WERKZEUG_PORT`). It is part of this repository.
- Delegated tasks. They go to the local file `tasks.db` when
  `KITELEFON_TASKS_DATABASE_URL` is empty. Nothing in this repository processes them
  (see "Delegation" below).

What does not run, or needs another repository:

- `sprachkurs` (private repository, French course, role 3). It is optional. Without it,
  install and tests work, and one thing is missing: Camille on digit 3. Dialling 3 then
  behaves like a digit without a character. The phone writes one warning to the log at
  every start. The package is in the dependency group `sprachkurs`, not in the normal
  dependencies, and it points to the private repository at a fixed commit. If you have
  read access, install it with `uv sync --extra dev --group sprachkurs`. Careful: a later
  `uv sync` without `--group sprachkurs` removes the package again. `uv run` does not.
  Tests that need the package are skipped when it is missing.
- `rundfunk` (private repository): the "Elektra" speech device and its bridge. It is only
  needed for hands-free mode (`freisprechen`). When `KITELEFON_RUNDFUNK_VERLEIH_URL` and
  `KITELEFON_RUNDFUNK_AGENT_TOKEN` are empty, hands-free mode is off. The tools then
  answer "not set up". The code that talks to the bridge is in `src/kitelefon/netz_audio.py`.
- `heim-agent` (public repository): it works through the task queue, sends results
  back by mail or as a callback (`rueckruf`). Without it,
  tasks stay in `tasks.db` and no mail or callback comes back. Callbacks are off by default
  (`KITELEFON_CALLBACK_PORT=0`).
- `mise-en-place` (public repository): shopping list and cookbook. It is optional.
  You need your own instance (`KITELEFON_MISE_EN_PLACE_URL` and
  `KITELEFON_MISE_EN_PLACE_SECRET`).
- Home Assistant (call counter, `HA_URL` and `HA_TOKEN`) is optional. When the
  values are missing, the phone counts calls but does not report them.

```
┌──────────────┐    PCM16 24kHz    ┌─────────────────────────┐
│  Dial        │ ─────────────────▶│  OpenAI Realtime API    │
│  + handset   │ ◀──────────────── │ (gpt-realtime-2.1)      │
└──────────────┘                   └─────────┬───────────────┘
                                             │ Function calling
                       ┌─────────────────────┼─────────────────────┐
                       ▼                     ▼                     ▼
                ┌──────────────┐     ┌──────────────┐     ┌──────────────┐
                │   Spotify    │     │ Mise-en-Place│     │  Claude API  │
                │  Connect →   │     │  Shopping    │     │ (Opus 5.5) → │
                │  Evoke Play  │     │   list +     │     │   recipe     │
                │              │     │  recipes     │     │  generator   │
                └──────────────┘     └──────────────┘     └──────────────┘
                                             ▲
                                             └── confirm_recipe
                                                 (POST /api/agent/recipes)
```

## What you can do on the phone

The roles speak German by default. Say the requests in German. The table shows them in English.

| Handset up, then say…                                   | What happens                                                       |
| ------------------------------------------------------- | ------------------------------------------------------------------ |
| "Play my playlist Sunday breakfast."                    | Your own playlist starts on the Evoke Play (through Connect). The cascade below decides which account is used. |
| "Play something by Queen."                              | Top tracks of the artist, through the search API.                  |
| "Who is singing this?"                                  | Reads out title and artist of the current track.                   |
| "Put rolls on the shopping list, six of them."          | Goes straight into Mise-en-Place.                                  |
| "Suggest something with pasta and spinach."             | Claude generates a complete recipe. The AI reads out the summary. "With garlic" refines it. "Yes, save it" stores it in Mise-en-Place. |
| "Do I have a recipe with eggplant?"                     | `search_recipes` queries the cookbook in Mise-en-Place and names at most three hits with title and time. `similar_recipes` and `read_recipe` follow when you ask. |
| "Remind me tomorrow morning about the bread, by email to X." | Goes into the task queue. `heim-agent` picks it up there. |

On the Mac as development machine: space bar = handset up/down,
1–9 = role. On the Pi: real hook switch and real dial.

## Architecture

- **Python ≥ 3.11, asyncio.** One event loop, clean cancellation when the
  caller hangs up mid-call, low CPU load on the Pi.
- **OpenAI Realtime API** (GA, WebSocket, PCM16 mono 24 kHz, semantic VAD).
  The function-calling schema ships with the tools (`src/kitelefon/tools.py`).
  The realtime loop routes incoming calls to the matching handlers.
- **Platform abstraction through a protocol.** `HookSwitch` and `Dialer` each
  have a keyboard implementation (Mac) and a GPIO implementation (Pi).
  `KITELEFON_PLATFORM=mac|pi` switches between them.
- **Live tools run synchronously during the conversation** (music, shopping list,
  recipe generation and saving). **Long tasks are written to the task queue
  with `delegate_task`** (Postgres, with SQLite as the fallback). `heim-agent`
  picks them up in Postgres.
- **The state machine in the realtime client is explicit** (CONNECTING → SESSION_CREATED
  → LISTENING → USER_SPEAKING → ASSISTANT_RESPONDING → …). This helps debugging.
  The session is pre-warmed during the dial tone.
- **Jitter buffer for audio out.** Half duplex on the Mac against echo
  (`KITELEFON_HALF_DUPLEX=true`), full duplex on the Pi (the real handset
  isolates speaker and microphone).

## Live integrations

### Spotify (two-account cascade)

The phone controls the **Pure Evoke Play** (default), the **sound system** or
the **Mac** through Spotify Connect. The device comes as the parameter `geraet`
(`evoke` | `anlage` | `mac`), and the account follows the person (telefon-ai#60).
The Connect name of each device is set in `SPOTIFY_DEVICE_NAME`,
`SPOTIFY_DEVICE_NAME_ANLAGE` and `SPOTIFY_DEVICE_NAME_MAC`.

The phone uses the Mac only when the caller names it ("on the Mac", "on my computer").
Without `SPOTIFY_DEVICE_NAME_MAC`, the phone takes the only device of type
Computer. If there are several (for example a web player), it says their names
and plays nothing. The Mac is in the device list only while its Spotify app is
open. If it is missing, the phone says so. Without
`SPOTIFY_DEVICE_NAME_MAC`, an open web player counts as the Mac while the Mac
app is closed. Setting the name prevents this. The phone does not open the app
and does not wake the Mac.

With Spotify Duo (two accounts), the phone does
**not** recognize the caller by voice. A cascade decides who is calling:

1. The caller says their name during the call: the name is used for the whole conversation. The phone does
   not ask for it.
2. The caller names themselves in the request: "This is Florian, play my evening
   list". The name is passed on directly.
3. Unknown: the handler searches for the playlist in **both** accounts. Exactly one
   hit: it plays. More than one: the AI asks a precise question. No hit: the AI
   asks which account.

PKCE OAuth per account with `scripts/spotify_auth.py --account <name>`. The
generated `token_<name>.json` files contain refresh tokens
(automatic rotation is persisted). Some playlists do not appear in
`/me/playlists` (for example lists shared by other people). For these, a small
`playlists.json` maps a name to a URI. At the first music request, the service
checks each ID once and reports dead entries in the journal. Spotify's
algorithmic lists (Daylist, Discover Weekly, Release Radar) have not been
available to third-party apps at all since November 2024. `spotify_play` says
this directly and does not search (telefon-ai#66).

For a mood, a genre or a theme ("music that goes with Clint Eastwood"), the
model uses `kind=mix` and names about twelve titles itself. The handler searches
them, keeps only hits where title and artist both match, and starts them with one
play call. It creates no playlist and saves nothing to the library. It takes at
most 15 titles and searches for at most 8 seconds. The answer lists the titles
it left out.

#### Renew the token (expired)

You see it in the journal: `Spotify-Token-Refresh für 'konto2' fehlgeschlagen
(HTTP 400): invalid_grant`. On the phone, the AI says that the login has
expired. The flow runs on the Mac, because the Pi has no browser.

Spotify ends a refresh token 180 days after the login. A refresh does not make
this time longer
([Spotify](https://developer.spotify.com/documentation/web-api/tutorials/refreshing-tokens)).
Each account needs its own login. The script writes the date of the login to
`spotify_logins.json` next to the token files (no secret, gitignored), in the
form `{"konto2": "2026-12-28"}`. In the last 14 days, the phone and Elektra say
when the login ends: once a day for each account, after the first music request
that works. For a login that is older than this file, add the line by hand to
the file on the Mac, then copy the file to the Pi. Without a date there is no
warning.

```bash
# 1. Log out of Spotify in the browser or use a private window,
#    so that the login uses the right account.
cd ~/Development/ki-telefon && uv run python scripts/spotify_auth.py --account konto2
# 2. Copy the files to the Pi (both are gitignored; the token keeps permissions 600).
#    spotify_logins.json replaces the file on the Pi, so it must list all accounts.
scp token_konto2.json spotify_logins.json kitelefon:~/telefon-ai/
# 3. Restart the service. The accounts are loaded at start, not per call:
ssh kitelefon 'sudo systemctl restart kitelefon.service'
```

To check without a call, use the tool service on the Pi (token from `.env`):

```bash
curl -s -X POST http://127.0.0.1:8081/werkzeuge/spotify_now_playing \
  -H "x-agent-token: $TOKEN" -H 'content-type: application/json' -d '{"wer":"konto2"}'
```

After that, the journal must show `POST https://accounts.spotify.com/api/token "HTTP/1.1 200 OK"`.
A `204 No Content` from `currently-playing` only means "nothing is playing".

As of 16.09.2026: `/me/player/devices` lists, for each account, only the devices
that this account addressed last (account 1: Evoke, account 2: sound system).
Both accounts can use both devices, but they do not see both at the same time.
When the wanted device is missing in the list of the chosen account, the phone
says what to do ("Die Anlage kennt das Konto von Paula noch nicht. Bitte
verbinde dich einmalig mit deinem iPhone in der Spotify-App mit der Anlage
…", in English: the sound system does not know Paula's account yet, please
connect once from your iPhone in the Spotify app). A takeover is not possible
with web API, Home Assistant or Zeroconf `addUser` with our app ID (measured
16./18.09.2026). So the code does not try it.

### Mise-en-Place (family household app)

- **Shopping list:** `add_shopping_item` posts directly to
  `POST /api/agent/shopping/items` (bearer auth, `AGENT_FAMILY_EMAIL`
  sets the family).
- **Recipes:** `suggest_recipe` calls the **Claude API** on the phone side
  (Opus 5.5 with `messages.parse()` and a Pydantic schema, prompt caching for
  the system prompt). The module keeps the draft in memory. The realtime AI gets
  a summary to read out. For refinements ("less cream"), the recipe is generated
  again. When the caller agrees, `confirm_recipe` posts to
  `POST /api/agent/recipes`. Mise-en-Place adds the nutrition values
  fire-and-forget. A later `modify_recipe` first reads the recipe back
  (`GET /api/agent/recipes/{id}`), which keeps the edits made in the app. The
  phone sends ingredients and steps only if they changed. If the tabs of a menu
  recipe hold more than the flat lists, it refuses such a change.
- **Search the cookbook:** `search_recipes` (`GET /api/agent/recipes`, search text
  and filters `quick`, `proteinRich`, `fiberRich`), `similar_recipes`
  (`/{id}/similar`) and `read_recipe` (`/{id}`, for questions about ingredients,
  amounts or steps and when cooking starts, not already for the plain search).
  The code cuts the list of hits to three. Elektra gets all three through the
  tool service.

### Delegation

`delegate_task(agent_type, description, deliver_via, deliver_to)` writes to
Postgres when `KITELEFON_TASKS_DATABASE_URL` is set, and to SQLite (`tasks.db`)
when it is empty or the database is not reachable. When the variable is set, the
phone sends buffered tasks to Postgres later: at the next start, or after the next
task that Postgres accepts. A buffered task that Postgres
later rejects because of its content stays as `failed` in `tasks.db`; a new task
that it rejects is not stored, and the model is asked to give it again.

The program that works through the queue is deliberately not part of this
repository. It is `heim-agent`, a separate repository, and it runs on the host
`raspi-agent`. The contract between the two is the table `tasks` in Postgres.
The column `konsument` says who takes a task. Tasks with `konsument = 'sprachkurs'`
(the evaluation after a French session) go to `sprachkurs-mcp`, a service from the
private repository `sprachkurs`. `heim-agent` takes all others. It also delivers the
results of both. Neither of them sees tasks that are only in `tasks.db`. Details:
`docs/superpowers/specs/2026-08-09-delegations-schnittstelle-design.md`.

Mails go only to the names in `KITELEFON_PERSONEN` and to addresses from
`NOTIFY_ERLAUBTE_ADRESSEN` (comma separated, case does not matter, empty means
no free address; same name as in heim-agent). This applies to `deliver_to` in
`delegate_task` and `zustellung_aendern`, and to `an` in `ergebnis_per_mail` and
`per_mail_schicken`. `per_mail_schicken` sends a text from the running
conversation by mail (the character writes subject and text itself). The queue
creates a finished task, and the deliverer of heim-agent sends the mail. The local
SQLite buffer cannot do this and says no honestly. The tool rejects every other
target with an error message and creates or changes nothing. The message does not
contain the allowed addresses. An empty target still means the default recipient.
Calls in the code that set the target themselves (the evaluation mail of the
language course) bypass the tool and are not affected.

### Weather and place of residence

`get_weather` asks Open-Meteo (no key). According to the prompt, weather
questions always go through it, never through `web_suche` (#141). With
`KITELEFON_WOHNORT=<place>`, this place applies when the caller names none or
says "here", "at our place", "at home" or "at my place" (in German: "hier",
"bei uns", "zuhause", "bei mir"). The prompt then names it too. Empty (default)
leaves everything as before: without a place, the character asks. The value
is in the 1Password environment of the repository, like all the others.

### Web search and household memory

- `web_suche` searches the web (Claude API with web search) and returns a short answer to read out.
- `merke` stores a note under a topic (for example "Urlaub Italien"). After that, the topic appears in the prompt with its count.
- `erinnere` reads out the notes of a topic.
- `vergiss` deletes the notes of a topic. With more than one hit, it deletes nothing.

Elektra gets all four through the tool service (below). The daily limit for
searches is `KITELEFON_WEBSUCHE_MAX_PRO_TAG` (default 50, `0` blocks the search).
`ANTHROPIC_API_KEY` must be set for this.

### Tool service for Elektra (rundfunk)

The speech device in the living room must be able to do everything the phone can
do (rundfunk#31). The phone does not copy Spotify tokens, Mise-en-Place keys
and queue access. It offers its tools over HTTP instead
(`src/kitelefon/werkzeugdienst.py`): `GET /werkzeuge` returns the
function-calling schemas, `POST /werkzeuge/<name>` runs one, with the same
handlers as in a conversation. Not included: `ergebnis_per_mail` (needs a
running callback) and the tools of the language course. Switch it on in `.env`:

```
KITELEFON_WERKZEUG_PORT=8081
KITELEFON_WERKZEUG_TOKEN=<secret>     # same value as RUNDFUNK_TELEFON_TOKEN on agent-pi
```

Without a token, the service does not start. It runs tools with our secrets.

### French on the kitchen display, without the handset

Camille also talks through a device that the rundfunk bridge lends, for example
the kitchen display. The handset is not involved and stays usable. The
conversation is the same as at digit 3, with the same model, error list and
evaluation. The code is `src/kitelefon/remote_lesson.py`. The commands go
through the tool service above, with the same port and token. The commands also
need the two `KITELEFON_RUNDFUNK_*` values from the next section.

| Request | Effect |
|---|---|
| `GET /lesson` | status |
| `POST /lesson/start`, body `{"device": "kueche"}` | starts in the background. Without a body the device is `kueche` |
| `POST /lesson/pause` | closes the microphone and returns the device to the bridge |
| `POST /lesson/resume` | borrows the device again, Camille continues |
| `POST /lesson/stop` | ends the lesson and saves it. With `KITELEFON_SPRACHKURS_ENQUEUE=true` the evaluation follows |

The answer is always the status: `state` (`off`, `starting`, `listening`,
`thinking`, `speaking`, `paused`, `ended`), `reason`, `detail`, `caption`
(Camille's last sentence), `device` and `elapsed_s` (without pauses). If a
command does not fit the state, the answer is 409 with a `message`.

Differences from a call:

- After 2 minutes of silence the lesson pauses. The lesson clock stands still,
  and Elektra answers again in the kitchen. Camille does not ask after 15 seconds
  whether you are still there.
- All pauses together last 30 minutes at most. After that the lesson ends and is
  saved. This limit keeps the session below the 60 minutes after which OpenAI
  closes it, because the lesson itself takes up to 21.
- From minute 17 on, Camille leads to the end of the lesson. From then on, 45
  seconds of silence end the lesson.
- If the device is lost, the lesson pauses. `resume` borrows it again.
- While a French call runs at the handset, `start` and `resume` answer 409. The other way
  round is not blocked: a call to digit 3 during a lesson in the kitchen is a
  second lesson.

Try it on the Pi (take the token from `.env`):

```bash
curl -s -X POST -H "X-Agent-Token: $TOKEN" http://127.0.0.1:8081/lesson/start
curl -s -H "X-Agent-Token: $TOKEN" http://127.0.0.1:8081/lesson
curl -s -X POST -H "X-Agent-Token: $TOKEN" http://127.0.0.1:8081/lesson/stop
```

### Hands-free through Elektra (rundfunk, #38)

The reverse way: the conversation stays with the phone (same OpenAI session,
role, memory, tools). Only the audio path moves to the speech device in the
living room. The rundfunk bridge lends the device as a network audio device
through `ws://<bridge>:8000/verleih`. It is PCM16 mono 24 kHz in both
directions. The contract is in `rundfunk/src/rundfunk/verleih.py`.
Here `src/kitelefon/netz_audio.py` (`NetzAudioIO`) takes over, with the same
interface as `AudioIO`. The `CallManager` swaps the backend during a running
conversation (`audio_umschalten` / `audio_zurueck`). When the bridge loses the
device, or no microphone frames arrive any more (after 5 to 8 s), the audio returns to the
handset by itself, without lending the device again. Hanging up always ends the
call and returns the device. The device is half duplex: while it speaks, it does
not listen. Switch it on in `.env`:

```
KITELEFON_RUNDFUNK_VERLEIH_URL=ws://agent-pi.local:8000/verleih
KITELEFON_RUNDFUNK_AGENT_TOKEN=<secret>   # same value as RUNDFUNK_AGENT_TOKEN on agent-pi
```

Both empty = no hands-free mode. The tools then answer "not set up", and the
characters do not get the prompt section for it at all.

**Triggers.** There are two ways. Both work only in a running conversation:

- **By voice:** "switch to loud", "hands-free on", "make it loud" (German:
  "schalte auf laut", "Freisprecheinrichtung ein", "mach mal laut"). The
  character calls the tool `freisprechen` and says briefly that you now talk
  through Elektra. "Make it quiet again" or "back to the handset" (German: "mach
  wieder leise", "zurück zum Hörer") calls `hoerer_zurueck`. When Elektra is busy
  (radio, its own conversation), the character says so and gives the reason.
  When the bridge is not reachable, it says "Elektra ist nicht erreichbar"
  (Elektra is not reachable). In both cases the conversation stays in the handset.
- **By dial:** **digit 1** during the conversation switches. Once to Elektra,
  once more back to the handset. All other digits do nothing during the
  conversation (digit 0 still shuts down only *before* the conversation). Digits
  that were still in the queue before the conversation are dropped when the
  conversation starts. This applies only to the real dial on the Pi. On the Mac,
  the keyboard is read only before the conversation.

Hanging up always ends the call and returns the device, wherever the audio is
at that moment. The tool service (above) does not offer
`freisprechen`/`hoerer_zurueck`. They make no sense from Elektra.

## Setup

```bash
git clone https://github.com/dragondiver/ki-telefon.git
cd ki-telefon
uv sync --extra dev
cp .env.example .env
# At least enter OPENAI_API_KEY.
# Optional: ANTHROPIC_API_KEY (recipes), SPOTIFY_* + token_*.json (music),
#           KITELEFON_MISE_EN_PLACE_SECRET (shopping list/recipes).

# Spotify, once per account (opens the browser):
uv run python scripts/spotify_auth.py --account <name>
```

Start:

```bash
uv run python -m kitelefon
```

`python3.11 -m venv .venv && .venv/bin/pip install -e ".[dev]"` works as well.

With read access to the private `sprachkurs` repository, add the French course
(digit 3): `uv sync --extra dev --group sprachkurs`.

**Keys (Mac dev):**

- Space bar: handset up / down
- 1–9: choose a role (see `roles.py`: Hamburger, Swabian, **Camille
  (French course)**, Mad Professor, Gardener, French Chef,
  Tech Enthusiast, Java Developer from India, Artificial Intelligence). Role 8
  speaks English, role 3 speaks French, all others speak German.
- Ctrl+C: quit

## On the Pi

Hardware: Pi 5, USB sound card, original hook switch (GPIO 5),
dial (GPIO 26), optionally an H-bridge for the real bell.
(A move to the CM5 was tested and reversed because of defective hardware.
See `docs/pi-inbetriebnahme.md` §10/§11.)

```bash
# on the Pi:
sudo apt install -y libportaudio2   # system library for sounddevice (not in the uv lock)
uv sync --extra pi                  # gpiozero + lgpio
# with access to sprachkurs: uv sync --extra pi --group sprachkurs
python scripts/list_audio.py        # check: USB card + default device visible
```

`deploy/kitelefon.service` sets `KITELEFON_PLATFORM=pi` and
`KITELEFON_HALF_DUPLEX=false` (the real handset isolates acoustically) with
`Environment=`, not the `.env`. The `.env` is the same on Mac and Pi (1Password
environment `telefon-ai/.env`, heim-agent#87).
When you start the app on the Pi by hand and not through systemd, set both
values yourself (`KITELEFON_PLATFORM=pi KITELEFON_HALF_DUPLEX=false uv run kitelefon`).
Otherwise the defaults `mac` and half duplex apply.

The audio device is **not** chosen with an environment variable. The code takes
the ALSA `default`. On a fresh OS, create a resampling `plug` default
(24 kHz → 48 kHz). Otherwise you get `paInvalidSampleRate`. See
`docs/verkabelung.md` → "USB-Soundkarte konfigurieren".

Diagnostic scripts for the hardware:

```bash
python scripts/test_gpio.py         # hook switch live (GPIO 5)
python scripts/test_dial.py         # dial live (GPIO 26), shows the digit
python scripts/test_bell.py         # bell: 2 strikes (GPIO 17/27/22)
python scripts/test_bell_sweep.py   # tune the bell sound (frequency/duty)
python scripts/test_bell_probe.py   # log the 5V rail while the bell rings
```

### Check the model's tool calls (without a call)

`scripts/werkzeugaufruf_probe.py` runs the role "Künstliche Intelligenz"
(full prompt with topic list, `ALL_TOOL_SCHEMAS`, model of the role) against the
realtime API with **text instead of audio**. A sentence goes in. You check which
tool was called with which arguments, and whether the text says "noted"
without a call. The tools are not run. They get fixed fake results. The script
measures prompt, schemas and model, not speech recognition. After each change to
these, run it by hand. Do not run it in CI and not by cron (decision in #111).
The key comes from the environment, never in the repository or the output:

```bash
set -a; . ~/Development/ki-telefon/.env; set +a
uv run python scripts/werkzeugaufruf_probe.py --wiederholungen 3
# --fall NAME (repeatable), --ausfuehrlich (calls and text per run), --max-laeufe 100
```

Cases times repetitions must be at most `--max-laeufe` (default 100). If not,
the script stops and sends nothing. With 24 cases, 3 repetitions are 72 runs.
For more repetitions, set `--max-laeufe` explicitly.

The cases are the list `FAELLE` in the script. Output: rate per case and per
turn, "promise without call", tokens and run time. There is no threshold. The
exit code shows only technical errors. One run costs about 10,000 input tokens
per answer (the prompt is large). The script handles the account limit of
200,000 tokens/min by waiting and repeating.

**Multi-turn cases (#116).** A case is either one sentence (a string, as before)
or a sequence of `Zug(satz, erwartet, argument_enthaelt, ...)`. Turn 2 goes out
only when the answer to turn 1 is complete, with tool calls and fake results,
in the same conversation. Each turn is scored. The rate of a case counts a run as
correct only when all scored turns are correct. The table shows one row per
turn under each multi-turn case. A turn with `informativ=True` (a call and a
question are both allowed) is recorded ("n× without call, calls: …") but is in no
rate. `erwartet=None` means: **no** tool may come (turn 1 of `vergiss_nach_ja`).
A technical error in a turn (for example a rate limit) cancels the conversation
and counts the whole run as an error. The rate limit repeats the whole run.
`--max-laeufe` and `--wiederholungen` count **runs (conversations)**, not turns:
5 repetitions of `vergiss_nach_ja` are 5 runs with 10 turns. The multi-turn cases
are `rueckruf_delegation` (turn 1 informative, turn 2 expects `delegate_task`
with `deliver_via` callback) and `vergiss_nach_ja` (turn 1 no `vergiss`, turn 2
`vergiss` with topic Italien). The prompt is built without the hands-free part
(`freisprechen=False`). Production passes `self._freisprechen`.

## Bell

Original alarm clock bell through an L298N H-bridge, fed by an MT3608 step-up
converter (~27 V) on the 5 V pins of the Pi. Wiring and measured values:
`docs/stromversorgung.md`.

```bash
KITELEFON_BELL_ENABLED=true    # default; on the Mac only console output
KITELEFON_STARTUP_RING=true    # default: ring once at start
```

### Auto call

After N seconds of quiet, the AI calls by itself. The phone rings, and when you
lift the handset, a random role starts (without dialing). The session is
pre-warmed while the phone rings, so the microphone is free at once.

```bash
KITELEFON_AUTOCALL_DELAY_S=30    # 0 = off (default)
KITELEFON_AUTOCALL_MAX_RINGS=5
```

## Shut down with the dial

When the Pi sits in the housing, there is no keyboard. With the option
switched on, **digit 0** shuts it down cleanly: a shutdown tone (three falling
tones), then a grace period. **Hanging up cancels it.**

```bash
KITELEFON_SHUTDOWN_DIGIT_ENABLED=true    # default: false
KITELEFON_SHUTDOWN_GRACE_S=5
KITELEFON_SHUTDOWN_COMMAND="sudo shutdown -h now"
```

On the dial, the 0 is the longest turn, so it is hard to hit by accident. The
grace period is the second safeguard.

**Set up passwordless sudo.** Otherwise `shutdown` waits for a password that
nobody can enter on the phone, and nothing seems to happen (at least the log says so):

```bash
echo "$USER ALL=(root) NOPASSWD: /sbin/shutdown" | sudo tee /etc/sudoers.d/kitelefon-shutdown
sudo chmod 440 /etc/sudoers.d/kitelefon-shutdown
```

**You can switch it on again only through the power supply.** A Pi that is shut
down cannot be woken with the dial. When you move the phone, this is exactly the
right procedure.

The safe way back always works:

```bash
ssh kitelefon.local 'sudo shutdown -h now'
```

The default is **off**. Turn it on only when you want a phone that can shut
itself down.

## Autostart (systemd)

In the closed housing, the phone must come up by itself after every power
failure. Unit file: `deploy/kitelefon.service`.

```bash
sudo cp ~/telefon-ai/deploy/kitelefon.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now kitelefon
```

Operation:

```bash
systemctl status kitelefon
journalctl -u kitelefon -f          # live log
sudo systemctl restart kitelefon    # after git pull
sudo systemctl stop kitelefon       # to debug by hand
```

Three details in the unit that are easy to miss when you build your own:

- **Full path to `uv`.** systemd does not have the PATH of the login shell.
  `ExecStart=uv …` fails with "No such file or directory".
- **`KillSignal=SIGINT`.** `__main__.py` catches `KeyboardInterrupt` and
  cleans up in its `finally` blocks, above all `bell.close()`. With SIGTERM,
  Python dies at once, and the bell coil could stay energized at ~27 V.
- **`StartLimitIntervalSec=0`, and it must be in `[Unit]`.** At boot, the USB
  sound card appears a few seconds later than the service. The first start may
  fail. Without this line, systemd gives up for good after five tries, and
  nobody in the living room types `systemctl reset-failed`. In `[Service]`,
  systemd ignores the key and only writes one line in the journal. The service
  then seems to run correctly, without the safeguard.

When the service runs, a manual `uv run` is **not** needed any more. If both run
at the same time, they fight for the sound card and the GPIO pins.

Log to a file you can tail:

```bash
KITELEFON_LOG_LEVEL=DEBUG uv run kitelefon
tail -f kitelefon.log
```

### Detailed documentation

The files are in German.

- **`docs/pi-inbetriebnahme.md`**: chronicle of the Pi commissioning with
  lessons learned (carbon microphone, cold solder joint, wrong GU pads,
  contact bounce, platform factory bug).
- **`docs/verkabelung.md`**: pin assignment, terminal legend FeTAp 611-2,
  soldering the handset, bell through the H-bridge.

## Remote access (Tailscale)

So that the Pi is reachable away from home too. `kitelefon.local` works only
in the same network:

```bash
# once on the Pi:
curl -fsSL https://tailscale.com/install.sh | sudo sh
sudo tailscale up --hostname=kitelefon
# prints a URL; confirm it in the browser with the Tailscale account
```

After that, use `ssh kitelefon` from the Mac (entry in `~/.ssh/config` with
`HostName kitelefon.<tailnet>.ts.net`). The service starts along with the
system. The install script takes care of this.

**Tailscale does not replace a network.** It only builds the tunnel on top. At
a foreign place, the Pi still needs internet: the Wi-Fi there or the phone hotspot
(see next section).

### Add a new Wi-Fi on the road

On site, when no known network is there, you have a chicken-and-egg problem:
without a network there is no Tailscale. So it must happen directly on the Pi:

```bash
sudo nmcli dev wifi connect "<SSID>" password "<password>"
```

## Take the phone along (second Wi-Fi)

For demonstrations away from home, the Pi learns a second Wi-Fi, for example the
hotspot of a phone. NetworkManager simply takes the network it finds at that
moment. `autoconnect-priority` decides only when both are there.

```bash
# Do not type the password. If it is the same, the command fetches it
# itself from the existing profile (only root may read it).
PSK=$(sudo nmcli -s -g 802-11-wireless-security.psk con show "<home Wi-Fi>") \
&& sudo nmcli con add type wifi con-name "<hotspot>" ifname wlan0 ssid "<hotspot>" \
     wifi-sec.key-mgmt wpa-psk wifi-sec.psk "$PSK" \
     connection.autoconnect yes connection.autoconnect-priority 5 \
&& sudo nmcli con modify "<home Wi-Fi>" connection.autoconnect-priority 10
```

On the iPhone, **"Allow Others to Join"** must be on (otherwise no SSID is
sent at all), and so must **"Maximize Compatibility"**. Then the hotspot uses
2.4 GHz and not 5 GHz. This goes through the Bakelite housing much better.

**Order at the demo place:** switch the hotspot on first, then plug in the Pi.
The systemd service waits for `network-online.target`.

### Pitfall: `nmcli dev wifi list` lies without root

As a normal user, the list shows only the cache. A hotspot that you just
switched on is missing and looks as if it does not transmit. polkit refuses the
forced rescan with `not authorized`. For a reliable result, always use:

```bash
sudo nmcli dev wifi rescan; sleep 10; nmcli -f SSID,SIGNAL,FREQ dev wifi list
```

The same applies to `nmcli con up`: over a non-interactive SSH session, it
fails with `Not authorized to control networking`.

## Memory per role

```bash
KITELEFON_ROLE_MEMORY=true uv run kitelefon
```

Each character is a separate acquaintance: **what Hein knows, Marlene does not
know.** This is on purpose and not for convenience. A shared store would be more
useful but would destroy the fiction.

There are two lifetimes:

- **Facts** (preferences, a few personal data) stay, at most eight per role.
  They are the reason why a reunion feels like one.
- **The last conversation** expires after 14 days. A person who remembers a
  casual detail after a month does not seem familiar but uncanny.

After the call, Claude distills both from the transcript and stores them in
`tasks.db` (table `role_memory`). At the next call, they are in the system
prompt as their own section. The prompt tells the character to use them in
passing and **not to list them**.

The upper limits are tight. The memory goes into the system prompt, and a bloated
prompt weakens exactly the behavior rules (answer length, one question per
answer, restraint with dialect).

The default is `false`, because it costs one Claude call after each call.

## Demo recording

Optional WAV recording of the AI's answer in each conversation (not the
caller's side):

```bash
KITELEFON_RECORD_CALLS=true uv run kitelefon
# → recordings/YYYYMMDD_HHMMSS_<role>.wav (24 kHz mono PCM16)
```

The default is `false`. Useful for family videos: a phone films the telephone,
the WAV is recorded at the same time, and you lay it over the cut later.

## French course (digit 3)

Digit 3 of the dial starts a conversation session with **Camille**, the
French language course assistant. The assistant uses the package `sprachkurs`
as a **git dependency at a fixed commit**. It keeps progress, grammar and
evaluations in its own database. The package is in a private repository and
optional. See "For readers outside this household".

The CallManager triggers the opening line of the character only at `in_call`
(`session.begruessen()`). Before that, it ran into the ringback tone and the
first barge-in removed it. Tools in `STILLE_WERKZEUGE` (`note_error`) do not
trigger an answer after their result. Speaking tools (`get_weather`,
`get_news_fr`) keep the catch-up mechanism. When a language course call starts,
the phone fetches weather (Rennes) and news into a stock in advance (valid for
30 min and 2 h). The tool calls in the conversation then answer from memory.
Errors are never cached.

A microphone watchdog runs in every call. When the frame supply of the input
stream stops for longer than `MIC_TOT_S`, the stream is reopened, up to two
times. The stream delivers continuously, also in silence, so no frames means dead.
PortAudio status changes now go to the log. When the learner is silent for
longer than 15 s in the language course, Camille asks up to two times in a friendly
way ("Tu es toujours là ?"). After that, the silence is accepted. The transcription
track runs on `gpt-transcribe` (Whisper-1 hallucinated English sentences into the
log). It is deliberately not pinned to French, because German is allowed on low
levels. Since 06.09., the watchdog also checks the **content**: a device can deliver
frames on time that contain only zeros. For the caller, this is the same as a dead
stream (session 11). When the signal stays absent for longer than `MIC_STILL_S`,
the stream is reopened in the same way. The threshold `SIGNAL_SCHWELLE` is
deliberately very low. It separates a dead device from a quiet room, not speaking
from thinking.

### Prerequisites

- **`SPRACHKURS_DATABASE_URL`:** enter it in `.env` (for example
  `postgresql://...`). The database is a separate instance that Camille manages.
- **Bootstrap once:** before the first session runs:
  ```bash
  uv run sprachkurs-bootstrap   # in the ki-telefon directory; comes with sprachkurs
  ```
  The script initializes the tables in the production DB.

### Feature flag `KITELEFON_SPRACHKURS_ENQUEUE` and spool

Each session normally goes to **Postgres** (the sprachkurs DB, see
`SPRACHKURS_DATABASE_URL` above): learning state, noted errors, transcript.
The spool folder (`sprachkurs_spool/`) is **only the error path**. When the DB
access fails at the end of a session (no network, Postgres not reachable),
`sprachkurs_call.py` writes a JSON file there instead. When a single `note_error`
write fails, only the errors that are not yet written land there, not the whole
session again. A log line marks each case (`log.exception` on the DB error,
`log.info` at the end, with the spool path).

At every start, the phone writes the spool files to the sprachkurs DB in the
background (`_kurs_spool_nachtragen` in `src/kitelefon/__main__.py`). This needs the
package `sprachkurs` and `KITELEFON_SPRACHKURS_LERNENDE`. A finished file moves to
`sprachkurs_spool/erledigt/` and is not deleted. When a file fails, it stays in the
folder, and the next start tries again.

- **`KITELEFON_SPRACHKURS_ENQUEUE`** (default: `false`) concerns only the
  **evaluation task** after the session (a mail to the learner with a summary),
  not the session itself. When it is `false`, this task is not created at all.
  When it is `true`, the task goes to the remote queue (or locally to `tasks.db`
  when the remote queue is not configured or not reachable). For a session in the
  spool, the phone creates the task only when it writes the file to the DB. The task
  has the value `sprachkurs` in the column `konsument`. `heim-agent` has this column
  and filters the queue by it.

### Context snapshot (offline net)

Snapshot and error tone belong **to ki-telefon**, not to the sprachkurs
package. After each successful session start, `sprachkurs_call.py` rewrites the
file `sprachkurs_kontext.txt` in the phone directory (learning progress metadata
from Postgres). At the next call, the database connection or one of the three start
queries can be unreachable. Then `start_sprachkurs_call()` reads this snapshot
and starts **offline**. There is no `session_id` and no error persistence during
the conversation (errors are only buffered in memory). When the caller hangs up,
everything goes to the spool. When no snapshot exists either, the call ends with
`SprachkursNichtVerfuegbar`. Instead of a silent line, the phone plays an error
tone for now (`pcm16_shutdown_tone`, reused from the shutdown signal). A spoken
error announcement is still open (spec §7.6).

### Change the model

The realtime model for Camille only can be set separately with
**`KITELEFON_SPRACHKURS_MODEL`** (default: `gpt-realtime-2.1-mini`). All other
roles use `KITELEFON_OPENAI_MODEL` (default: `gpt-realtime-2.1`).

### Deploy to the Pi

The Pi pulls the code directly from GitHub. `sprachkurs` is a git dependency at
a fixed commit (`rev` in `pyproject.toml`), in the dependency group `sprachkurs`.
`uv sync --extra pi --group sprachkurs` fetches exactly this state. Without the group,
the phone runs without digit 3, and `uv sync` removes the package again.
A neighbor checkout is not needed.

Once (git access to the private sprachkurs plus database access):

```bash
ssh kitelefon.local
git config --global url."git@github.com:dragondiver/".insteadOf "https://github.com/dragondiver/"
echo 'SPRACHKURS_DATABASE_URL=…' >> ~/telefon-ai/.env  # value as on the Mac
```

Every Mac that runs `uv sync --group sprachkurs` needs the same `insteadOf` line. uv fetches
sprachkurs through the https URL, and the line redirects it to the SSH key.

### Raise sprachkurs

A new Camille (prompt, canon, learning state) reaches the phone only when
ki-telefon enters the new commit:

```bash
git -C ../sprachkurs fetch && git -C ../sprachkurs rev-parse origin/main
# enter the hash as rev in pyproject.toml [tool.uv.sources], then:
uv lock && uv run --extra dev --group sprachkurs python -m pytest -q
```

Do it as a PR in ki-telefon, then `deploy/push.sh --ziel <host>`. When you work on
both repositories at the same time, link the local state as editable for a while
(`uv pip install -e ../sprachkurs`, then `uv run --no-sync …`) and do not commit
that.

Each update:

```bash
ssh -t kitelefon.local 'bash -lc "cd ~/telefon-ai && git pull && uv sync --extra pi --group sprachkurs && \
  sudo systemctl restart kitelefon && systemctl is-active kitelefon"'
```

(`bash -lc`, because a non-interactive SSH session does not have `uv` in the
PATH otherwise. `-t`, so that sudo can ask for the password.)

`deploy/push.sh` does exactly this in one call from the Mac, with a safeguard:
when telefon-ai on the Pi has uncommitted changes, it stops and does not
overwrite them. `deploy/push.sh --ziel <host> --ohne-klingeln` suppresses the function
ring at the restart.

No rsync any more: a mirrored state looks like dozens of uncommitted changes on
the Pi and blocks every later `git pull`. Test unpushed intermediate states
through a pushed branch that you check out on the Pi.

## Tests

```bash
uv run --extra dev python -m pytest -q            # unit tests, fast
uv run --extra dev python -m pytest -q -m live    # real OpenAI Realtime API (skipped by default)
uv run --extra dev python -m pytest -q -m pi      # only on Pi hardware
```

Without the package `sprachkurs`, the tests that need it are skipped. For the
full suite use `uv run --extra dev --group sprachkurs python -m pytest -q`.

Always start with `uv run --extra dev python -m pytest`, not with a plain
`pytest`. A foreign pytest in the PATH (for example from Homebrew) collects the
tests wrongly.

## Conventions

- New code, comments and docs are English. Existing German text stays until a
  task converts it. Prompts and the texts that callers hear stay German.
  `README.md` is English and `README.de.md` is German. A change to one goes into
  the other in the same pull request.
- No secrets in the repository: `.env` and `token_*.json` are in `.gitignore`.
- Hardware-dependent code always sits behind a protocol interface, so that
  development can happen fully on the Mac.

## Mac dev pitfalls

Both are documented in detail in `CLAUDE.md` (German). Read them when you trip
over them in the first test:

1. **Microphone permission for the terminal.** When the AI hears nothing
   although frames go out, macOS has denied the terminal process the mic access.
   System Settings → Privacy → Microphone.
2. **OPENAI_API_KEY in the shell overrides `.env`.** `python-dotenv` does not
   override existing environment variables by default. When auth still fails:
   check `env | grep OPENAI_API_KEY` and `unset` it if needed.

## References

- Make magazine "KI-Telefon", issue 2/26, Dirk Wahl
- Reference fork, local: `~/Development/_archiv/refs/KITELEFON/KI-Telefon/`
- Hardware pin assignment: `docs/verkabelung.md` (German); Realtime session and event names: `src/kitelefon/realtime.py`

## Glossary of German terms in the code

These German words occur as identifiers, file names, environment variables or in
comments. The third column names one file where you find the term.

| Term | Meaning | Where |
| --- | --- | --- |
| `rueckruf` | callback: a finished result that heim-agent sends to the phone. The phone rings and reads it out | `src/kitelefon/rueckruf.py` |
| `werkzeugdienst` | tool service: the HTTP service that offers the phone's tools to other devices | `src/kitelefon/werkzeugdienst.py` |
| `werkzeug`, `STILLE_WERKZEUGE` | tool; "silent tools" do not trigger an answer after their result | `src/kitelefon/realtime.py` |
| `haushalt` | household: the memory that the whole household shares, sorted by topic | `src/kitelefon/haushalt.py` |
| `gedaechtnis` | memory: what one character remembers from earlier calls | `src/kitelefon/memory.py` |
| `merke`, `erinnere`, `vergiss` | remember, recall, forget: the three tools of the household memory | `src/kitelefon/tools.py` |
| `vorrat`, `vorrat_leeren` | stock (prefetched weather and news); "empty the stock" clears this cache | `src/kitelefon/agents/weather.py` |
| `zustellung`, `zustellweg` | delivery, delivery channel: how a result reaches the person (`deliver_via`) | `src/kitelefon/tasks.py` |
| `zusteller` | deliverer: the part of heim-agent that sends results out | `src/kitelefon/tasks.py` |
| `konsument` | consumer: a column in the task table that says which processor takes the task | `src/kitelefon/tasks.py` |
| `freisprechen`, `hoerer_zurueck` | speak hands-free; back to the handset | `src/kitelefon/tools.py` |
| `hoerer` | handset | `src/kitelefon/call_manager.py` |
| `waehlscheibe` | rotary dial | `src/kitelefon/dialer/gpio.py` |
| `klingel` | bell | `src/kitelefon/bell/` |
| `figur`, `rolle` | character (the persona that talks) and role (the digit you dial) | `src/kitelefon/roles.py` |
| `wachhund` | watchdog: checks that the microphone and the handset still work | `src/kitelefon/call_manager.py` |
| `schnappschuss` | snapshot: the saved context for an offline start of the language course | `src/kitelefon/sprachkurs_call.py` |
| `begruessen` | greet: start the opening line of the character | `src/kitelefon/realtime.py` |
| `ansagen` | announcements: short prerecorded sounds (`.pcm`) | `src/kitelefon/ansagen.py` |
| `geraet` | device: the Spotify speaker, `evoke`, `anlage` (sound system) or `mac` | `src/kitelefon/agents/spotify.py` |
| `wohnort` | place of residence, used for "weather here" | `src/kitelefon/config.py` |
| `personen` | people: the short names of the household members who may get mail | `src/kitelefon/personen.py` |
| `lernende` | learner: the person who takes the French course | `src/kitelefon/config.py` |
| `auswertung` | evaluation: the summary mail after a language course session | `src/kitelefon/sprachkurs_call.py` |
| `themenurteil` | topic judgement: asks Claude whether a new topic name belongs to an existing topic | `src/kitelefon/agents/themenurteil.py` |
| `verleih` | lending: the rundfunk bridge lends the speech device to the phone | `src/kitelefon/netz_audio.py` |
| `anrufzaehler` | call counter: counts calls per day and reports them to Home Assistant | `src/kitelefon/anrufzaehler.py` |
