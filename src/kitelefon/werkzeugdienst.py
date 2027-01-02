"""Werkzeug-Dienst: die Werkzeuge des Telefons für andere Geräte im Haus.

Florian, 13.09.2026: „Alles, was telefon-ai kann, sollte auch über Elektra
gehen." Elektra (rundfunk, das Sprachgerät im Wohnzimmer) hat eine eigene
OpenAI-Sitzung, aber keine Spotify-Tokens, keinen Mise-en-Place-Schlüssel und
keinen Zugang zur Aufgaben-Queue — all das liegt hier. Statt es zu kopieren,
stellt das Telefon seine Werkzeuge über HTTP bereit; rundfunk meldet sie bei
OpenAI unter denselben Namen an und reicht Aufrufe durch.

    GET  /werkzeuge          -> {"werkzeuge": [<Function-Calling-Schemas>]}
    POST /werkzeuge/<name>   -> {"ergebnis": <was der Handler zurueckgibt>}
    X-Agent-Token: <geheim>  Pflicht

    401 Token · 404 unbekanntes Werkzeug oder Pfad · 413 über MAX_BODY
    411 Transfer-Encoding statt Content-Length
    400 kein JSON oder unlesbare Content-Length

Bewusst ohne Web-Framework, wie `rueckruf.py`: zwei Routen, stdlib reicht.
Nicht fernbedienbar ist `ergebnis_per_mail` — es braucht einen laufenden
Rückruf am Telefon; ebenso `freisprechen`/`hoerer_zurueck` (#38), die den
Audioweg eines laufenden Gesprächs umlegen. `per_mail_schicken` (#59) ist
seit #63 dabei: Elektra darf einen Text aus dem Gespräch per Mail schicken.
Die Werkzeuge des Sprachkurses (Camille) fehlen ebenfalls: sie hängen am
Gesprächszustand (`sprachkurs_call.py`).

A lesson with Camille on a device of the bridge (`remote_lesson.py`) is started
and steered here too, with the same token:

    GET  /lesson          -> status
    POST /lesson/start    {"device": "kueche"}  -> status, starts in the background
    POST /lesson/pause    -> status, the device goes back to the bridge
    POST /lesson/resume   -> status, borrows the device again
    POST /lesson/stop     -> status, closes and evaluates the lesson

    status: {"state": "off|starting|listening|thinking|speaking|paused|ended",
             "reason": "…", "detail": "…", "caption": "…", "device": "…",
             "elapsed_s": 0}
    409 the request does not fit the state, {"message": "…", "lesson": status}

Who starts the lesson (a page, a recipe, a voice command) makes no difference.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable

from kitelefon.remote_lesson import LessonRefused, RemoteLesson
from kitelefon.rueckruf import _Fehler, koerper_laenge, token_gleich
from kitelefon.tools import ALL_TOOL_SCHEMAS, NUR_NAME_LOGGEN

log = logging.getLogger(__name__)

MAX_BODY = 64 * 1024
BODY_TIMEOUT_S = 10.0
# freisprechen/hoerer_zurueck (#38) haengen am Audioweg eines laufenden
# Gespraechs — von Elektra aus ergibt das keinen Sinn.
NUR_AM_TELEFON = {"ergebnis_per_mail", "freisprechen", "hoerer_zurueck"}
FERN_WERKZEUGE = [s["name"] for s in ALL_TOOL_SCHEMAS if s["name"] not in NUR_AM_TELEFON]

LESSON_COMMANDS = ("start", "pause", "resume", "stop")
# The bridge's name for the kitchen display, used when the caller names no device.
LESSON_DEVICE = "kueche"

Ausfuehren = Callable[[str, dict], Awaitable[dict]]


def _antwort(status: int, daten: dict) -> bytes:
    grund = {
        200: "OK",
        400: "Bad Request",
        401: "Unauthorized",
        404: "Not Found",
        405: "Method Not Allowed",
        409: "Conflict",
        411: "Length Required",
        413: "Content Too Large",
    }
    koerper = json.dumps(daten, ensure_ascii=False).encode()
    kopf = [
        f"HTTP/1.1 {status} {grund.get(status, 'Error')}",
        "Content-Type: application/json; charset=utf-8",
        f"Content-Length: {len(koerper)}",
        "Connection: close",
    ]
    return ("\r\n".join(kopf) + "\r\n\r\n").encode("latin-1") + koerper


async def _lies(reader: asyncio.StreamReader) -> tuple[str, str, dict[str, str], bytes]:
    kopf = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=10)
    zeilen = kopf.decode("latin-1").split("\r\n")
    methode, pfad, *_ = zeilen[0].split(" ")
    kopfzeilen: dict[str, str] = {}
    for z in zeilen[1:]:
        if ":" in z:
            name, wert = z.split(":", 1)
            # Nur HTTP-Leerraum, siehe rueckruf.py.
            kopfzeilen[name.strip().lower()] = wert.strip(" \t\r\n")
    laenge = koerper_laenge(kopfzeilen, MAX_BODY)
    # Ohne Frist hielte ein Client mit Content-Length und ohne Body die
    # Verbindung endlos offen (der Dienst prueft den Token erst danach).
    koerper = (
        await asyncio.wait_for(reader.readexactly(laenge), timeout=BODY_TIMEOUT_S)
        if laenge
        else b""
    )
    return methode, pfad.split("?", 1)[0], kopfzeilen, koerper


async def _lesson_command(lesson: RemoteLesson, command: str, body: bytes) -> bytes:
    """Run one of LESSON_COMMANDS and answer with the status."""
    try:
        args = json.loads(body.decode("utf-8") or "{}")
        if not isinstance(args, dict):
            raise ValueError("JSON object expected")
        device = args.get("device", LESSON_DEVICE)
        if not isinstance(device, str) or not device.strip():
            raise ValueError("device must be a name")
    except ValueError as e:  # UnicodeDecodeError and JSONDecodeError are ValueErrors
        return _antwort(400, {"message": f"invalid body: {e}"})
    log.info("Lesson command: %s", command)
    try:
        if command == "start":
            await lesson.start(device.strip())
        elif command == "pause":
            await lesson.pause()
        elif command == "resume":
            await lesson.resume()
        else:
            await lesson.stop()
    except LessonRefused as e:
        log.info("Lesson command %s refused: %s", command, e)
        return _antwort(409, {"message": str(e), "lesson": lesson.status()})
    return _antwort(200, lesson.status())


def make_handler(ausfuehren: Ausfuehren, *, token: str, lesson: RemoteLesson | None = None):
    schemas = [s for s in ALL_TOOL_SCHEMAS if s["name"] in FERN_WERKZEUGE]

    async def behandle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                methode, pfad, kopf, koerper = await _lies(reader)
            except _Fehler as e:
                log.warning("Werkzeug-Anfrage abgewiesen (%d): %s", e.status, e.text)
                writer.write(_antwort(e.status, {"message": e.text}))
                await writer.drain()
                return
            except (TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError) as e:
                log.warning("Werkzeug-Anfrage kaputt: %s", e)
                return
            if not token or not token_gleich(kopf.get("x-agent-token", ""), token):
                writer.write(_antwort(401, {"message": "Token fehlt oder stimmt nicht"}))
            elif lesson is not None and pfad.rstrip("/") == "/lesson" and methode == "GET":
                writer.write(_antwort(200, lesson.status()))
            elif (
                lesson is not None
                and methode == "POST"
                and pfad.startswith("/lesson/")
                and pfad.removeprefix("/lesson/") in LESSON_COMMANDS
            ):
                writer.write(await _lesson_command(lesson, pfad.removeprefix("/lesson/"), koerper))
            elif pfad.rstrip("/") == "/werkzeuge" and methode == "GET":
                writer.write(_antwort(200, {"werkzeuge": schemas}))
            elif pfad.startswith("/werkzeuge/") and methode == "POST":
                name = pfad[len("/werkzeuge/") :].strip("/")
                if name not in FERN_WERKZEUGE:
                    writer.write(_antwort(404, {"message": f"unbekanntes Werkzeug: {name}"}))
                else:
                    try:
                        args = json.loads(koerper.decode("utf-8") or "{}")
                        if not isinstance(args, dict):
                            raise ValueError("JSON-Objekt erwartet")
                    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as e:
                        writer.write(_antwort(400, {"message": f"kein gültiges JSON: {e}"}))
                    else:
                        if name in NUR_NAME_LOGGEN:
                            # Mailtext und Empfaenger gehoeren nicht ins Log.
                            log.info("Fernaufruf %s", name)
                        else:
                            log.info(
                                "Fernaufruf %s(%s)",
                                name,
                                json.dumps(args, ensure_ascii=False)[:120],
                            )
                        try:
                            ergebnis = await asyncio.wait_for(ausfuehren(name, args), 30)
                        except Exception as e:  # noqa: BLE001 — der Aufrufer soll es vorlesen koennen
                            if name in NUR_NAME_LOGGEN:
                                # Ausnahmetext und Traceback koennen Mailtext
                                # und Empfaenger enthalten (#104).
                                kurz = type(e).__name__
                                log.error("Fernaufruf %s fehlgeschlagen: %s", name, kurz)
                            else:
                                log.exception("Fernaufruf %s fehlgeschlagen", name)
                                kurz = f"{type(e).__name__}: {e}"
                            ergebnis = {"ok": False, "error": kurz}
                        writer.write(_antwort(200, {"ergebnis": ergebnis}))
            else:
                writer.write(
                    _antwort(404, {"message": "nur GET /werkzeuge und POST /werkzeuge/<name>"})
                )
            await writer.drain()
        except Exception:  # noqa: BLE001 — ein kaputter Aufruf darf nicht alles reissen
            log.exception("Fehler im Werkzeug-Dienst")
        finally:
            writer.close()

    return behandle


async def start_server(
    ausfuehren: Ausfuehren,
    *,
    host: str,
    port: int,
    token: str,
    lesson: RemoteLesson | None = None,
) -> asyncio.AbstractServer:
    server = await asyncio.start_server(
        make_handler(ausfuehren, token=token, lesson=lesson), host, port
    )
    log.info(
        "Werkzeug-Dienst auf %s:%d (%d Werkzeuge, Token: %s)",
        host,
        port,
        len(FERN_WERKZEUGE),
        "ja" if token else "NEIN — Dienst nimmt nichts an",
    )
    return server
