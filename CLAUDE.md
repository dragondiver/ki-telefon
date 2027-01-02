# ki-telefon — Projekt-Kontext für Claude

## Worum es geht

KI-Telefon nach Vorbild des Make-Magazin-Projekts „KI-Telefon" (Ausgabe 2/26),
erweitert um einen Agenten-Pfad: während eines Realtime-Gesprächs erkennt das
Modell per Function-Calling, dass eine Aufgabe delegiert werden muss, und
schreibt sie in eine Queue. Wer diese Queue abarbeitet,
ist bewusst nicht Teil dieses Repos — siehe Hinweis zum allgemeinen Agenten
weiter unten.

### Französischkurs (Ziffer 3, seit 2026-08-17)

Camille ersetzt die Berlinerin. Die gesamte Didaktik (Prompt, Kanon,
Level-Regeln, Lernzustand) lebt im Schwester-Repo `sprachkurs`, eingebunden
als **Git-Abhängigkeit auf festem Commit** (`rev` in `pyproject.toml`, seit
telefon-ai#81). Neue sprachkurs-Stände kommen nur durch Anheben von `rev` an —
siehe README.de.md, „sprachkurs anheben". Ein Nachbar-Checkout ist nicht nötig.

**Das Paket ist optional (#18).** `sprachkurs` steht nicht in `dependencies`,
sondern in der Dependency-Group `sprachkurs`, und ist nicht in den
Standardgruppen. Installieren: `uv sync --extra dev --group sprachkurs`
(Mac, Pi: `uv sync --extra pi --group sprachkurs`). **Ein `uv sync` ohne die
Gruppe entfernt das Paket wieder aus dem Venv.** `uv run` tut das nicht (es
gleicht nur ein, räumt nichts ab); `uv run --no-sync` auch nicht. Ohne Paket
ist Ziffer 3 eine Ziffer ohne Figur (`roles.rolle_verfuegbar`,
`sprachkurs_call.sprachkurs_verfuegbar` über `importlib.util.find_spec`), und
der Start loggt eine Warnung. Ein kaputter Import bei vorhandenem Paket
bleibt laut. Neue Stellen, die Figuren aufzählen, müssen `rolle_verfuegbar`
beachten. Tests, die das Paket brauchen: `pytest.importorskip("sprachkurs")`.
Spec und Pläne: `sprachkurs/docs/superpowers/`. Eckpunkte im Code hier:

- `sprachkurs_call.py` — Sitzungskontext, Offline-Schnappschuss, Spool
- `Sitzungsuhr` in `call_manager.py` — Phasen-Events (13/17/21 min, TALK_LESS),
  dazu Stille-Nachfrage (15 s, max. 2×) und, unabhängig davon, der
  Mikro-Wachhund gegen einen toten Input-Stream
- Rolle 3 hat `sprachkurs=True`: eigener Prompt-Bypass in
  `full_instructions`, eigene `tool_schemas` (note_error, get_news_fr,
  get_weather), Modell über `KITELEFON_SPRACHKURS_MODEL`
- `remote_lesson.py` — dieselbe Stunde ohne Hörer auf einem geliehenen Gerät
  (Küchen-Display), gesteuert über `/lesson` im Werkzeug-Dienst. Unabhängig vom
  `CallManager`, eigene Pausen, gemeinsamer Abschluss `sprachkurs_abschliessen`
  in `__main__.py`
- Camille ist von Autocall und Rückruf-Botendienst ausgeschlossen (bewusst)
- `KITELEFON_SPRACHKURS_ENQUEUE` ist standardmäßig aus (`config.py`). heim-agent
  filtert die Queue inzwischen nach `konsument`

Entwicklung läuft auf Mac (Tastatur als Hookswitch + Wählscheibe), Ziel ist
der Pi 5. (Ein CM5-Versuch scheiterte an defekter Hardware — Historie in
`docs/pi-inbetriebnahme.md` §10/§11.)

## Architektur-Eckpunkte (in Brainstorming festgelegt)

- Python ≥ 3.11, asyncio, kein Web-Framework. Klein und Pi-freundlich.
- **Delegations-Erkennung:** Function-Calling im Realtime-Modell (Variante A).
  Ein generisches Tool `delegate_task(agent_type, description, deliver_via)`.
  Keine zweite NLU-Schicht.
- **Der allgemeine Agent ist bewusst kein Teil von ki-telefon.** Er ist das Repo
  `heim-agent` und läuft auf raspi-agent. Der Vertrag dazwischen ist die Tabelle
  `tasks` in Postgres (Remote-Queue). Ist sie nicht konfiguriert oder nicht
  erreichbar, landen Aufgaben lokal in `tasks.db` (SQLite). Ist `role_memory` an,
  liegt dort auch das Gedächtnis der Figuren.
- **Audio:** `sounddevice` (PortAudio) auf Mac + Pi identisch.
  PCM16 mono 24 kHz — natives Format der OpenAI Realtime API, kein Resampling.
- **Zielhardware Pi:** Pi 5 (Model B). Pi Zero 2 W explizit nicht Ziel.
  Ein Umzug auf ein Compute Module 5 (CM5-NANO-B) wurde versucht und wegen
  defekter Hardware rückabgewickelt — `docs/pi-inbetriebnahme.md` §10/§11.
- **Plattform-Switch:** env `KITELEFON_PLATFORM=mac|pi` wählt
  Hookswitch-Implementierung. Keine `if platform.system()`-Verteilung im Code.

## GPIO-Callback

Im GPIO-Callback keine blockierenden Audio-Aufrufe. Nur Flag setzen,
Audio-Aktion danach im normalen Programmfluss.

## Realtime-Sitzung: was der Code nicht erklärt

- `temperature` ist in der GA-Version kein Session-Parameter.
- **Pre-Warming der Session** während Wähl-/Freiton-Phase. Mikrofon erst nach
  Hörer-Abnahme bzw. Wahl-Abschluss freigeben, sonst sendet man Freiton an
  die KI.

## Bewusste Unterschiede zur Referenz

- **Asyncio statt Threading.** Geringere CPU-Last auf Pi, weniger Lock-Wirrwarr,
  bessere Cancellation für Hangup-Mid-Call.
- **`sounddevice` statt `pyaudio`.** Eine Lib für Capture + Playback, läuft auf
  Mac und Pi identisch, kein PortAudio-Mix.
- **Plattform-Abstraktion explizit.** Hookswitch/Dialer als Protocol mit zwei
  Implementierungen (Keyboard für Mac, GPIO für Pi).
- **Function-Calling für Delegation.** Die Referenz hat keinen Agenten-Pfad —
  das ist unser zentraler Mehrwert.
- **SQLite-Queue** statt nur ephemeres Gespräch. Tasks überleben Anruf-Ende.

## Mac-Dev-Stolpersteine

- **Mikrofon-Berechtigung:** Wenn KI nichts hört obwohl die Pipeline läuft
  (`input_audio_buffer.append` Frames gehen raus, aber als Null-Bytes,
  Server-VAD triggert nie) → macOS gibt dem Terminal-Prozess (Ghostty etc.)
  keinen Mic-Zugriff. Systemeinstellungen → Datenschutz → Mikrofon → Terminal
  aktivieren. Notfalls erstmal mit `python -c "import sounddevice as sd;
  sd.rec(24000,24000,1,'int16'); sd.wait()"` den OS-Dialog provozieren.
- **`.env` wird nicht überschrieben:** python-dotenv + pydantic-settings
  überschreiben per Default keine bestehenden Env-Vars. Wenn `.env` korrekt
  ist aber Auth trotzdem failt: `env | grep <VARNAME>` checken, ggf. unsetten.

## Konventionen

- Neuer Code, Kommentare und neue Doku sind Englisch. Bestehende deutsche Texte
  bleiben, bis ein Auftrag sie umstellt. Prompts und Texte, die Anrufer hören, bleiben
  Deutsch. `README.md` ist Englisch, `README.de.md` Deutsch. Eine Änderung an der
  einen geht im selben PR in die andere.
- Tests mit pytest. Hardware-abhängige Tests laufen nur mit `pi`-Marker.
- Keine geheimen Daten ins Repo: `.env`-File für `OPENAI_API_KEY`.

## Referenz-Repo-Pfad

`~/Development/_archiv/refs/KITELEFON/KI-Telefon/Code/` — vor allem `main.py`,
`openai_ws.py`, `handset.py`, `roles.py`, `bell.py` lesen, wenn
hardware-/protokoll-spezifische Fragen auftauchen.
