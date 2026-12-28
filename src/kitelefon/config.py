import logging
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

VAD_TYPES = ("semantic_vad", "server_vad")
VAD_EAGERNESS = ("low", "medium", "high", "auto")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="KITELEFON_", extra="ignore")

    platform: Literal["mac", "pi"] = "mac"
    db_path: Path = Path("tasks.db")
    # Delegationen wandern nach Railway-Postgres; ohne URL bleibt alles lokal
    # in tasks.db (Entwicklung, Notbetrieb).
    tasks_database_url: str | None = None
    log_level: str = "INFO"
    openai_api_key: str = Field(..., validation_alias="OPENAI_API_KEY")
    openai_model: str = "gpt-realtime-2.1"
    half_duplex: bool = (
        True  # suppress mic while speaker plays; set False on Pi (handset provides isolation)
    )
    record_calls: bool = False  # WAV-Mitschnitt jeder KI-Antwort nach recordings/
    # Gedaechtnis pro Rolle: Fakten dauerhaft, letztes Gespraech 14 Tage.
    # Getrennt je Figur — was Hein weiss, weiss Marlene nicht. Kostet nach
    # jedem Anruf einen Claude-Aufruf, deshalb bewusst abschaltbar.
    role_memory: bool = False
    # Satzende-Erkennung. semantic_vad (Standard): das Modell beurteilt am
    # Gesagten, ob der Satz fertig klingt, und wartet bei einem angefangenen
    # Satz laenger (#58). server_vad: reine Stillezeit, Schwellwert und
    # Pause aus den vad_*-Werten unten. Rueckweg ohne Deploy:
    # KITELEFON_VAD_TYPE=server_vad.
    vad_type: str = "semantic_vad"
    # Nur bei semantic_vad: wie schnell das Modell den Zug beendet.
    # low laesst den Anrufer ausreden. Erlaubt: low, medium, high, auto.
    vad_eagerness: str = "medium"
    # Server-VAD (nur bei vad_type=server_vad). Gratwanderung zwischen
    # Fehl-Barge-in (zu niedrig) und nicht erkannten leisen/tiefen Stimmen
    # (zu hoch). Am Geraet abstimmen.
    vad_threshold: float = 0.6
    vad_prefix_padding_ms: int = 500
    # War 500ms, brach am 2026-08-12 bei nachdenklichem Sprechen mit
    # Denkpausen ("Kannst du... äh... raussuchen") in bis zu vier Fragmente
    # auseinander, das Modell antwortete auf jedes einzelne. 800ms als Test
    # (docs/befunde-2026-08-12-gespraechsanalyse.md, Befund 2) — reagiert
    # dafür etwas träger.
    vad_silence_ms: int = 800
    bell_enabled: bool = True  # Klingel ansteuern (auf dem Mac nur Konsolen-Ausgabe)
    startup_ring: bool = True  # beim Start einmal klingeln als Funktionstest
    autocall_delay_s: float = 0.0  # Sekunden Ruhe bis die KI selbst anruft; 0 = aus
    autocall_max_rings: int = 5
    # Ziffer 0 fährt den Pi herunter (Auflegen während der Gnadenfrist bricht ab).
    # Braucht passwortloses sudo, siehe README.de.md → "Herunterfahren per Wählscheibe".
    shutdown_digit_enabled: bool = False
    shutdown_grace_s: float = 5.0
    shutdown_command: str = "sudo shutdown -h now"
    # Rueckrufe des Heim-Agenten: er schickt fertige Ergebnisse hierher, das
    # Telefon klingelt und liest vor. Port 0 schaltet den Zuhoerer ab.
    # Ohne Token startet der Zuhoerer nur auf Loopback (127.0.0.1/localhost);
    # auf jedem anderen Host wird ein Token verlangt, sonst bleibt er aus.
    callback_port: int = 0
    callback_host: str = "0.0.0.0"
    callback_path: str = "/api/agent/callback"
    callback_token: str = ""
    mise_en_place_url: str = ""
    mise_en_place_secret: str = ""
    # Werkzeug-Dienst fuer andere Geraete (rundfunk/Elektra, rundfunk#31):
    # GET /werkzeuge, POST /werkzeuge/<name>. Port 0 = aus. Ohne Token nimmt
    # der Dienst nichts an — er fuehrt Werkzeuge mit unseren Geheimnissen aus.
    werkzeug_port: int = 0
    werkzeug_host: str = "0.0.0.0"
    werkzeug_token: str = ""
    # Websuche im Gespraech (web_suche): Obergrenze pro Kalendertag, damit eine
    # Schleife oder ein Missverstaendnis nicht teuer wird (rund 1 Cent je Suche).
    # 0 sperrt die Websuche.
    websuche_max_pro_tag: int = 50
    # Wohnort fuer "Wie ist das Wetter bei uns/hier?" (#141). Leer = keiner:
    # get_weather braucht dann wie bisher einen genannten Ort.
    wohnort: str = ""
    # Freisprechen ueber Elektra (#38): die rundfunk-Bridge verleiht das
    # Sprachgeraet als Netz-Audiogeraet (NetzAudioIO). URL des Verleih-
    # Endpunkts, z.B. ws://agent-pi.local:8000/verleih, und das Token,
    # das dort als RUNDFUNK_AGENT_TOKEN steht. Beides leer = kein Freisprechen.
    rundfunk_verleih_url: str = ""
    rundfunk_agent_token: str = ""
    # Spotify-Settings werden direkt aus os.environ in agents/spotify.py gelesen
    # (SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REDIRECT_URI,
    #  SPOTIFY_DEVICE_NAME, SPOTIFY_ACCOUNT_1, SPOTIFY_ACCOUNT_2)

    # --- Franzoesischkurs (Rolle 3, Spec ../sprachkurs) ---
    # Modell nur fuer Camille, getrennt von openai_model einstellbar.
    # Camille bleibt bei gpt-realtime-2.1-mini (#131); die Figuren laufen
    # seit #58 auf gpt-realtime-2.1 (openai_model).
    sprachkurs_model: str = "gpt-realtime-2.1-mini"
    # Name der Lernenden, wie er in der sprachkurs-Datenbank steht; zugleich
    # Empfaenger der Auswertungsmail. Steht nur in der .env (#149). Leer =
    # Camille meldet "Kurs nicht erreichbar", statt still zu scheitern.
    sprachkurs_lernende: str = ""
    # Queue an evaluation task after each course session (konsument="sprachkurs").
    # heim-agent has the konsument column and filters the queue by it, so its
    # worker does not take these tasks. Off by default; enable it in .env.
    sprachkurs_enqueue: bool = False
    # Offline-Netz (Spec §6): letzter Kontextblock als Datei, damit ein
    # Netzausfall beim Abheben nicht die Fehleransage bedeutet.
    sprachkurs_snapshot_path: Path = Path("sprachkurs_kontext.txt")
    sprachkurs_spool_dir: Path = Path("sprachkurs_spool")

    @field_validator("vad_type", "vad_eagerness", mode="before")
    @classmethod
    def _vad_wert_pruefen(cls, value, info):
        erlaubt = VAD_TYPES if info.field_name == "vad_type" else VAD_EAGERNESS
        vorgabe = cls.model_fields[info.field_name].default
        if isinstance(value, str) and value.strip().lower() in erlaubt:
            return value.strip().lower()
        # Das Telefon darf wegen eines Tippfehlers in der .env nicht
        # ausfallen: Vorgabe nehmen und laut warnen.
        logger.warning(
            "KITELEFON_%s=%r ist ungueltig (erlaubt: %s), nehme %s",
            info.field_name.upper(),
            value,
            ", ".join(erlaubt),
            vorgabe,
        )
        return vorgabe


def load_settings() -> Settings:
    return Settings()
