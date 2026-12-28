"""Rezept-Vorschläge via Claude API + Save-in-mise-en-place.

Flow:
  1. suggest_recipe(query): Claude generiert strukturiertes Rezept,
     als Entwurf (`_Stand.draft`) gespeichert. Rückgabe = kurze, vorlesbare Zusammenfassung
     für die Realtime-KI.
  2. Nutzer diskutiert mit Realtime-KI → ggf. suggest_recipe erneut
     (überschreibt den Entwurf).
  3. confirm_recipe(): Entwurf an mise-en-place posten. Die zurückgegebene
     id merken wir uns in `_Stand.saved`.
  4. modify_recipe(change): ändert den Entwurf — oder, wenn schon
     gespeichert wurde, das gespeicherte Rezept per PUT. Ohne das legte
     jede Verfeinerung nach dem Speichern ein zweites, fast identisches
     Rezept an. Grundlage ist dann der frisch gelesene Stand aus
     mise-en-place, damit Änderungen aus der App erhalten bleiben.
  5. discard_recipe(): Entwurf verwerfen.

Entwurf und gespeichertes Rezept gehören einem Aufrufer: dem Telefon
(Standard) oder dem Werkzeug-Dienst (Elektra, Küchen-Display; sie teilen sich
einen Stand, weil der Dienst nicht erfährt, welches Gerät fragt). Ein Telefonat
und ein Aufruf über den Dienst können gleichzeitig laufen und dürfen sich
nicht gegenseitig den Entwurf überschreiben.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Literal
from urllib.parse import quote

import anthropic
import httpx
from dotenv import load_dotenv
from pydantic import AfterValidator, BaseModel, BeforeValidator, Field, ValidationError

load_dotenv()
log = logging.getLogger(__name__)

# Opus 5.5 denkt immer mit, deshalb Aufwand "low" und mehr max_tokens.
# Messung 14.11.2026: 8,5-11 s statt 13-17 s mit Opus 4.7, gleichwertiges Rezept.
MODEL = "claude-opus-5-5"
EFFORT = "low"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Einzige Quelle der Einheiten: Literal, Prompt und das Werkzeug fuer die
# Einkaufsliste (tools.py) leiten sich davon ab. Die Langnamen unten und die
# Liste in mise-en-place muessen von Hand mitgezogen werden (Test prueft ersteres).
EINHEITEN = (
    "g",
    "kg",
    "ml",
    "l",
    "stueck",
    "el",
    "tl",
    "prise",
    "bund",
    "zweig",
    "stiel",
    "dose",
    "packung",
    "handvoll",
)
UNITS = Literal[EINHEITEN]  # type: ignore[valid-type]
# Copy of INGREDIENT_CATEGORIES in mise-en-place (src/lib/categories.ts), keep in
# sync by hand. The server stores anything else as "Sonstiges".
CATEGORIES = (
    "Obst & Gemüse",
    "Fleisch & Fisch",
    "Milchprodukte & Eier",
    "Brot & Backwaren",
    "Nudeln, Reis & Getreide",
    "Konserven & Fertigprodukte",
    "Gewürze & Kräuter",
    "Öle & Essig",
    "Tiefkühl",
    "Getränke",
    "Sonstiges",
)
MAX_SERVINGS = 100
# Wie RECIPE_LIMITS in mise-en-place (src/lib/validators.ts), von Hand
# mitzuziehen. Was darueber liegt, wird gekuerzt: die API antwortete mit 400,
# und eine harte Grenze im Modell verwuerfe das ganze Rezept, denn das
# Ausgabeschema erzwingt maxLength/maxItems nicht.
MAX_TITLE_LENGTH = 200
MAX_DESCRIPTION_LENGTH = 2000
MAX_STEPS = 100
MAX_STEP_LENGTH = 5000
MAX_TAGS = 30
MAX_TAG_LENGTH = 50
MAX_INGREDIENTS = 100
MAX_INGREDIENT_NAME_LENGTH = 300


def _text(maximum: int):
    """Auf `maximum` Zeichen kuerzen, gezaehlt wie in JavaScript (UTF-16)."""

    def kuerzen(wert: str) -> str:
        roh = wert.encode("utf-16-le", "surrogatepass")
        if len(roh) <= 2 * maximum:
            return wert
        log.warning("Rezept: Text auf %d Zeichen gekürzt", maximum)
        # "ignore" laesst ein halbiertes Surrogatpaar am Ende weg.
        return roh[: 2 * maximum].decode("utf-16-le", "ignore")

    return AfterValidator(kuerzen)


def _liste(maximum: int):
    def kuerzen(werte: list) -> list:
        if len(werte) > maximum:
            log.warning("Rezept: Liste von %d auf %d Einträge gekürzt", len(werte), maximum)
        return werte[:maximum]

    return AfterValidator(kuerzen)


def _ohne_leere(werte):
    if not isinstance(werte, list):
        return werte  # den Typfehler meldet Pydantic
    return [w for w in werte if not (isinstance(w, str) and not w.strip())]


Schritt = Annotated[str, _text(MAX_STEP_LENGTH)]
Tag = Annotated[str, _text(MAX_TAG_LENGTH)]


def _known_category(value):
    """An unknown category must not reject the whole recipe."""
    return value if value in CATEGORIES else "Sonstiges"


Category = Annotated[
    Literal[CATEGORIES],  # type: ignore[valid-type]
    BeforeValidator(_known_category),
]


class Ingredient(BaseModel):
    name: Annotated[str, _text(MAX_INGREDIENT_NAME_LENGTH)] = Field(..., min_length=1)
    amount: float = Field(default=1, ge=0)
    unit: UNITS = "stueck"
    category: Category = "Sonstiges"


class Recipe(BaseModel):
    title: Annotated[str, _text(MAX_TITLE_LENGTH)] = Field(
        ..., min_length=1, description=f"Höchstens {MAX_TITLE_LENGTH} Zeichen."
    )
    description: Annotated[str, _text(MAX_DESCRIPTION_LENGTH)] | None = Field(
        default=None, description=f"Höchstens {MAX_DESCRIPTION_LENGTH} Zeichen."
    )
    servings: int = Field(default=4, ge=1, le=MAX_SERVINGS)
    prep_time_minutes: int | None = Field(default=None, ge=0)
    cook_time_minutes: int | None = Field(default=None, ge=0)
    ingredients: Annotated[list[Ingredient], _liste(MAX_INGREDIENTS)] = Field(
        ..., min_length=1, description=f"Höchstens {MAX_INGREDIENTS}."
    )
    instructions: Annotated[list[Schritt], BeforeValidator(_ohne_leere), _liste(MAX_STEPS)] = Field(
        ...,
        min_length=1,
        description=f"Höchstens {MAX_STEPS} Schritte zu je {MAX_STEP_LENGTH} Zeichen.",
    )
    tags: Annotated[list[Tag], BeforeValidator(_ohne_leere), _liste(MAX_TAGS)] = Field(
        default_factory=list,
        description=f"Höchstens {MAX_TAGS} Stichworte zu je {MAX_TAG_LENGTH} Zeichen.",
    )


SYSTEM_PROMPT = f"""Du bist ein erfahrener Hobbykoch und entwirfst alltagstaugliche \
Familien-Rezepte für Mitteleuropa. Antworten knapp, präzise und gut umsetzbar.

Regeln:
- Mengen für die angegebene Anzahl Portionen
- Zutaten mit Mengen + Einheit ({", ".join(EINHEITEN)})
- 4–10 Zubereitungsschritte, jeweils ein klarer Satz
- Tags als kurze Stichworte (z.B. 'vegetarisch', 'schnell', 'pasta')
- Zeitangaben in Minuten, realistisch
- Wenn unklar: vernünftige Annahmen treffen, nicht zurückfragen
- Antwortsprache: Deutsch"""


TELEFON = "telefon"
DIENST = "dienst"


@dataclass
class _Stand:
    draft: Recipe | None = None
    # (id in mise-en-place, zuletzt gespeicherte Fassung). Changes start from
    # a fresh GET; the version only tells whether the draft it came from was
    # saved while a change was being generated.
    saved: tuple[str, Recipe] | None = None


_staende: dict[str, _Stand] = {}


def _stand(aufrufer: str) -> _Stand:
    return _staende.setdefault(aufrufer, _Stand())


_client: anthropic.AsyncAnthropic | None = None


def _get_client() -> anthropic.AsyncAnthropic:
    global _client
    if _client is None:
        _client = anthropic.AsyncAnthropic()
    return _client


def _format_summary(recipe: Recipe) -> str:
    """Kurze, vorlesbare Zusammenfassung für die Realtime-KI."""
    times = []
    if recipe.prep_time_minutes:
        times.append(f"{recipe.prep_time_minutes} Min Vorbereitung")
    if recipe.cook_time_minutes:
        times.append(f"{recipe.cook_time_minutes} Min Kochen")
    zeit = ", ".join(times) if times else "Zeit nicht angegeben"
    top_zutaten = ", ".join(i.name for i in recipe.ingredients[:5])
    extra = f" und {len(recipe.ingredients) - 5} weitere" if len(recipe.ingredients) > 5 else ""
    return (
        f"{recipe.title} für {recipe.servings} Portionen. "
        f"Zutaten: {top_zutaten}{extra}. "
        f"{zeit}. "
        f"{len(recipe.instructions)} Schritte."
    )


_EINHEIT_LANG = {
    "g": "Gramm",
    "kg": "Kilo",
    "ml": "Milliliter",
    "l": "Liter",
    "stueck": "Stück",
    "el": "Esslöffel",
    "tl": "Teelöffel",
    "prise": "Prise",
    "bund": "Bund",
    "zweig": "Zweig",
    "stiel": "Stiel",
    "dose": "Dose",
    "packung": "Packung",
    "handvoll": "Handvoll",
}
# Spoken units that change in the plural; all others are read as above.
_UNIT_PLURAL = {
    "zweig": "Zweige",
    "stiel": "Stiele",
    "prise": "Prisen",
    "dose": "Dosen",
    "packung": "Packungen",
}


def spoken_unit(key: str, amount, fallback: str) -> str:
    """Unit as read aloud: '1 Zweig', but '4 Zweige'."""
    if amount not in (None, 1) and key in _UNIT_PLURAL:
        return _UNIT_PLURAL[key]
    return _EINHEIT_LANG.get(key, fallback)


def _menge(zutat: Ingredient) -> str:
    """Vorlesbare Menge: '200 Gramm Mehl', nicht '200.0 g Mehl'."""
    zahl = int(zutat.amount) if zutat.amount == int(zutat.amount) else zutat.amount
    einheit = spoken_unit(zutat.unit, zutat.amount, zutat.unit)
    if zutat.unit == "stueck":
        return f"{zahl} {zutat.name}"
    return f"{zahl} {einheit} {zutat.name}"


def _details(recipe: Recipe) -> dict:
    """Das vollständige Rezept für die Realtime-KI.

    Bis 2026-08-08 bekam sie nur die Zusammenfassung zurück — Mengen und
    Zubereitungsschritte hat sie nie gesehen. Auf "lies mal die Schritte
    vor" blieb ihr deshalb nur, sie zu erfinden, und genau das tat sie
    auch: Jean-Luc spülte Kichererbsen, die im Rezept gar nicht vorkamen.
    """
    return {
        "titel": recipe.title,
        "portionen": recipe.servings,
        "zutaten": [_menge(z) for z in recipe.ingredients],
        "schritte": list(recipe.instructions),
    }


class KeinRezept(Exception):
    """Claude hat kein Rezept geliefert (Ablehnung oder leere Antwort)."""


async def _generate_recipe(query: str) -> Recipe:
    """Ein Rezept von Claude erzeugen. Eigene Funktion, damit Tests sie ersetzen."""
    response = await _get_client().beta.messages.parse(
        model=MODEL,
        max_tokens=8192,
        output_config={"effort": EFFORT},
        betas=[FALLBACK_BETA],
        fallbacks="default",
        system=[
            {
                "type": "text",
                "text": SYSTEM_PROMPT,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        messages=[{"role": "user", "content": query}],
        output_format=Recipe,
    )
    if response.stop_reason == "refusal" or response.parsed_output is None:
        raise KeinRezept(f"stop_reason={response.stop_reason}")
    return response.parsed_output


def _aenderungs_prompt(recipe: Recipe, change: str) -> str:
    """Bestehendes Rezept + Änderungswunsch → Prompt für die Neufassung."""
    return (
        "Hier ist ein bestehendes Rezept als JSON:\n\n"
        f"{recipe.model_dump_json(indent=2)}\n\n"
        f"Ändere es so: {change}\n\n"
        "Gib das vollständige geänderte Rezept zurück, nicht nur die Änderung. "
        "Behalte alles bei, was der Änderungswunsch nicht betrifft — "
        "insbesondere den Titel, sofern die Änderung ihn nicht unpassend macht. "
        "Zutaten und Schritte, die der Wunsch nicht betrifft, übernimmst du "
        "wortgleich und in derselben Reihenfolge, auch wenn es mehr als 10 "
        "Schritte sind oder ein Schritt lang ist. "
        "Soll die Beschreibung oder eine Zeitangabe entfallen, setze das Feld "
        "ausdrücklich auf null. Sollen alle Stichworte weg, gib tags als leere Liste an."
    )


async def handle_suggest_recipe(args: dict, aufrufer: str = TELEFON) -> dict:
    """Generiert ein Rezept via Claude und legt es als Draft ab."""
    stand = _stand(aufrufer)
    query = (args.get("query") or "").strip()
    if not query:
        return {"ok": False, "ack": "Was für ein Rezept soll ich vorschlagen?"}

    try:
        draft = await _generate_recipe(query)
    except (anthropic.APIError, KeinRezept, ValidationError) as exc:
        log.exception("recipe generation failed")
        return {
            "ok": False,
            "ack": "Mir fällt gerade kein Rezept ein, die KI antwortet nicht.",
            "error": str(exc),
        }

    stand.draft = draft
    summary = _format_summary(draft)
    log.info(
        "recipe draft: %s (%d ingredients, %d steps)",
        draft.title,
        len(draft.ingredients),
        len(draft.instructions),
    )
    return {"ok": True, "ack": summary, "title": draft.title, **_details(draft)}


def _payload(recipe: Recipe) -> dict:
    payload = {
        "title": recipe.title,
        "description": recipe.description,
        "servings": recipe.servings,
        "prepTime": recipe.prep_time_minutes,
        "cookTime": recipe.cook_time_minutes,
        "instructions": recipe.instructions,
        "tags": recipe.tags,
        "ingredients": [i.model_dump() for i in recipe.ingredients],
        "source": "ai_generated",
        "language": "de",
    }
    return {k: v for k, v in payload.items() if v is not None}


# Optional in the output schema, so the model may leave them out when it rewrites
# a recipe. Recipe field -> key in the API payload.
_KEPT_IF_OMITTED = {
    "description": "description",
    "prep_time_minutes": "prepTime",
    "cook_time_minutes": "cookTime",
    "servings": "servings",
    "tags": "tags",
}


def _zutaten_vergleich(rezept: Recipe) -> list[tuple[str, float, str]]:
    return [(z.name.strip(), z.amount, z.unit) for z in rezept.ingredients]


def _apply_change(neu: Recipe, basis: Recipe) -> tuple[Recipe, dict]:
    """The recipe after a change to `basis`, and the body for the PUT.

    A field the model did not name keeps its value and is not sent. Ingredients
    and steps are not sent if they equal those of `basis`, compared as
    mise-en-place does (sameContent): then it leaves the tabs alone. `null` is
    sent only for a field that had a value and was explicitly set to null;
    mise-en-place reads that as "clear it" (mise-en-place#403).
    """
    named = neu.model_fields_set  # read before model_copy, which adds to it
    kept = {
        field: getattr(basis, field)
        for field in _KEPT_IF_OMITTED
        if field not in named and getattr(basis, field) != getattr(neu, field)
    }
    merged = neu.model_copy(update=kept) if kept else neu
    body = _payload(merged)
    # Set when the recipe is created. A change must not overwrite what the app holds.
    del body["source"], body["language"]
    if _zutaten_vergleich(merged) == _zutaten_vergleich(basis):
        del body["ingredients"]
    if merged.instructions == basis.instructions:
        del body["instructions"]
    for field, key in _KEPT_IF_OMITTED.items():
        if field not in named:
            body.pop(key, None)
        elif getattr(neu, field) is None and getattr(basis, field) is not None:
            body[key] = None
    return merged, body


def _mise_en_place() -> tuple[str, str] | None:
    base_url = os.getenv("KITELEFON_MISE_EN_PLACE_URL", "").rstrip("/")
    secret = os.getenv("KITELEFON_MISE_EN_PLACE_SECRET", "")
    if not base_url or not secret:
        return None
    return base_url, secret


async def handle_confirm_recipe(args: dict, transport=None, aufrufer: str = TELEFON) -> dict:
    """Aktuellen Draft an mise-en-place posten."""
    stand = _stand(aufrufer)
    draft = stand.draft
    if draft is None:
        return {"ok": False, "ack": "Da ist noch kein Rezept zum Speichern."}

    ziel = _mise_en_place()
    if ziel is None:
        return {"ok": False, "ack": "Mise-en-Place ist nicht konfiguriert."}
    base_url, secret = ziel

    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as client:
            r = await client.post(
                f"{base_url}/api/agent/recipes",
                headers={"Authorization": f"Bearer {secret}"},
                json=_payload(draft),
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "ack": "Mise-en-Place antwortet gerade nicht.", "error": str(exc)}

    if r.status_code in (200, 201):
        # id merken, damit ein späteres "mach's mit Hähnchen" dieses Rezept
        # ändert statt ein zweites anzulegen.
        try:
            recipe_id = r.json().get("id")
        except ValueError:
            recipe_id = None
        stand.saved = (recipe_id, draft) if recipe_id else None
        # Nur den Entwurf wegräumen, den wir gespeichert haben: ein neuerer
        # Vorschlag währenddessen bleibt stehen.
        if stand.draft is draft:
            stand.draft = None
        return {"ok": True, "ack": f"'{draft.title}' habe ich in Mise-en-Place gespeichert."}
    log.error("save recipe failed: %s %s", r.status_code, r.text)
    return {"ok": False, "ack": "Speichern hat nicht geklappt.", "error": f"HTTP {r.status_code}"}


_VERSCHWUNDEN = {
    "ok": False,
    "ack": (
        "Das Rezept ist inzwischen verworfen worden, deshalb habe ich "
        "nichts geändert. Sag mir, wenn ich neu anfangen soll."
    ),
}


_GELOESCHT = {
    "ok": False,
    "ack": "Das Rezept gibt es in Mise-en-Place nicht mehr, deshalb habe ich nichts geändert.",
}
_NUR_IN_DER_APP = {"ok": False, "ack": "Dieses Rezept kann ich nur in der App ändern."}
_NICHT_GELESEN = (
    "Ich kann das Rezept gerade nicht aus Mise-en-Place lesen, deshalb habe ich nichts geändert."
)


_MEHRERE_GAENGE = {
    "ok": False,
    "ack": "Dieses Rezept besteht aus mehreren Gängen, das kann ich nicht ändern.",
}


def _nur_in_reitern(komponenten, rezept: Recipe) -> bool:
    """Whether a tab holds a step or ingredient that the flat lists lack.

    A menu import keeps only the steps of the first course in `instructions`.
    Changing ingredients or steps would empty the tabs and lose the rest.
    """
    schritte = {s.strip() for s in rezept.instructions}
    namen = {z.name.strip().casefold() for z in rezept.ingredients}
    for k in komponenten or []:
        if any(s not in schritte for s in _schritte_sauber(k.get("instructions"))):
            return True
        for name, _, _ in _zutaten_komponente(k.get("ingredients")):
            if str(name or "").strip() and str(name).strip().casefold() not in namen:
                return True
    return False


class _NurInDerApp(Exception):
    """The stored recipe cannot be written back from here without losing something."""


def _rezept_aus_api(daten: dict) -> Recipe:
    """The answer of GET /api/agent/recipes/[id] as a Recipe, without loss.

    The tabs (`components`) are not part of it, see _nur_in_reitern.

    KeyError, TypeError or ValueError mean an unusable answer. _NurInDerApp
    means a valid recipe that `Recipe` or the PUT cannot carry completely.
    """
    felder = {
        "title": daten["title"],
        "description": daten["description"],
        "servings": daten["servings"],
        "prep_time_minutes": daten["prepTime"],
        "cook_time_minutes": daten["cookTime"],
        "instructions": daten["instructions"],
        "tags": [t["tag"]["name"] for t in daten["tags"]],
        "ingredients": [
            {
                "name": z["ingredient"]["name"],
                "category": z["ingredient"]["category"],
                "amount": float(z["amount"]),  # Decimal arrives as a string
                "unit": z["unit"],
            }
            for z in daten["ingredients"]
        ],
    }
    try:
        rezept = Recipe.model_validate(felder)
    except ValidationError as exc:
        raise _NurInDerApp(str(exc)) from exc
    # Recipe cuts what is too long instead of rejecting it; that would be a loss.
    ohne_leere = {k: _ohne_leere(felder[k]) for k in ("instructions", "tags")}
    if (
        rezept.title != felder["title"]
        or rezept.description != felder["description"]
        or rezept.instructions != ohne_leere["instructions"]
        or rezept.tags != ohne_leere["tags"]
        or [z.name for z in rezept.ingredients] != [z["name"] for z in felder["ingredients"]]
    ):
        raise _NurInDerApp("shortened")
    return rezept


async def _gespeicherten_stand_lesen(
    stand: _Stand, transport
) -> tuple[Recipe | None, bool, dict | None]:
    """The saved recipe as mise-en-place has it now.

    Returns (recipe, whether its tabs hold more than the flat lists, None), or
    (None, False, result for the caller).
    """
    vorher = stand.saved
    assert vorher is not None
    daten, fehler = await _kochbuch_get(
        f"/api/agent/recipes/{quote(vorher[0], safe='')}", None, transport
    )
    if fehler:
        if fehler["ack"] == _NICHT_IM_KOCHBUCH:
            if stand.saved is vorher:
                stand.saved = None
            return None, False, dict(_GELOESCHT)
        if "error" not in fehler:  # not configured
            return None, False, fehler
        return None, False, {**fehler, "ack": _NICHT_GELESEN}
    try:
        rezept = _rezept_aus_api(daten)
        return rezept, _nur_in_reitern(daten["components"], rezept), None
    except _NurInDerApp as exc:
        log.info("recipe %s only editable in the app: %s", vorher[0], exc)
        return None, False, dict(_NUR_IN_DER_APP)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        log.error("recipe %s: unusable answer: %r", vorher[0], exc)
        return None, False, {"ok": False, "ack": _NICHT_GELESEN, "error": "unerwartete Antwort"}


async def handle_modify_recipe(args: dict, transport=None, aufrufer: str = TELEFON) -> dict:
    """Ändert den Entwurf — oder das zuletzt gespeicherte Rezept per PUT."""
    stand = _stand(aufrufer)
    change = (args.get("change") or "").strip()
    if not change:
        return {"ok": False, "ack": "Was soll ich am Rezept ändern?"}

    if stand.draft is None and stand.saved is None:
        return {"ok": False, "ack": "Da ist kein Rezept, das ich ändern könnte."}

    # Stand merken: während Lesen und Generierung (Sekunden) kann verworfen oder
    # bestätigt werden. Nach dem await prüfen wir gegen diesen Stand.
    vorher = None
    mehrere_gaenge = False
    if stand.draft is not None:
        basis = stand.draft
    else:
        vorher = stand.saved
        basis, mehrere_gaenge, fehler = await _gespeicherten_stand_lesen(stand, transport)
        if fehler:
            return fehler
    try:
        neu = await _generate_recipe(_aenderungs_prompt(basis, change))
    except (anthropic.APIError, KeinRezept, ValidationError) as exc:
        log.exception("recipe modification failed")
        return {
            "ok": False,
            "ack": "Das Ändern hat nicht geklappt, die KI antwortet nicht.",
            "error": str(exc),
        }
    neu, put_body = _apply_change(neu, basis)

    # Noch nicht gespeichert: nur den Entwurf ersetzen, nichts hochladen.
    if vorher is None and stand.draft is basis:
        stand.draft = neu
        log.info("recipe draft geändert: %s", neu.title)
        return {"ok": True, "gespeichert": False, "ack": _format_summary(neu), **_details(neu)}

    if vorher is None:
        # Der Entwurf ist weg oder ein anderer. Wurde genau er inzwischen
        # gespeichert, ändern wir das gespeicherte Rezept (PUT). Sonst nichts
        # wiederbeleben und nichts anlegen.
        if stand.saved is None or stand.saved[1] is not basis:
            return dict(_VERSCHWUNDEN)
        vorher = stand.saved
    elif stand.saved is not vorher:
        return dict(_VERSCHWUNDEN)

    if mehrere_gaenge and ("ingredients" in put_body or "instructions" in put_body):
        return dict(_MEHRERE_GAENGE)

    recipe_id = vorher[0]
    ziel = _mise_en_place()
    if ziel is None:
        return {"ok": False, "ack": "Mise-en-Place ist nicht konfiguriert."}
    base_url, secret = ziel

    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as client:
            r = await client.put(
                f"{base_url}/api/agent/recipes/{recipe_id}",
                headers={"Authorization": f"Bearer {secret}"},
                json=put_body,
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "ack": "Mise-en-Place antwortet gerade nicht.", "error": str(exc)}

    if r.status_code in (200, 201):
        if stand.saved is vorher:  # nicht währenddessen verworfen
            stand.saved = (recipe_id, neu)
        log.info("recipe %s aktualisiert: %s", recipe_id, neu.title)
        return {
            "ok": True,
            "gespeichert": True,
            "ack": f"Ich habe '{neu.title}' in Mise-en-Place geändert.",
            **_details(neu),
        }

    # Deleted between reading and writing. Never create it again.
    if r.status_code == 404:
        if stand.saved is vorher:
            stand.saved = None
        return dict(_GELOESCHT)

    log.error("update recipe failed: %s %s", r.status_code, r.text)
    return {"ok": False, "ack": "Das Ändern hat nicht geklappt.", "error": f"HTTP {r.status_code}"}


async def handle_discard_recipe(args: dict, aufrufer: str = TELEFON) -> dict:
    stand = _stand(aufrufer)
    stand.saved = None
    if stand.draft is None:
        return {"ok": True, "ack": "Okay, kein Rezept gespeichert."}
    title = stand.draft.title
    stand.draft = None
    return {"ok": True, "ack": f"'{title}' verworfen."}


# --- Kochbuch durchsuchen (mise-en-place, nur lesend) -------------------------

MAX_TREFFER = 3
FILTER = ("quick", "proteinRich", "fiberRich")
_MIN_FEHLER = "Mise-en-Place antwortet gerade nicht."
_NICHT_IM_KOCHBUCH = "Dieses Rezept gibt es im Kochbuch nicht."


async def _kochbuch_get(
    pfad: str, params: dict | None, transport
) -> tuple[dict | None, dict | None]:
    """GET gegen die Agent-API. Liefert (json, None) oder (None, fertiges Fehlerergebnis).

    Nie eine Exception nach aussen: ein Netzfehler darf das Gespräch nicht stören.
    """
    ziel = _mise_en_place()
    if ziel is None:
        return None, {"ok": False, "ack": "Mise-en-Place ist nicht konfiguriert."}
    base_url, secret = ziel
    try:
        async with httpx.AsyncClient(timeout=15, transport=transport) as client:
            r = await client.get(
                f"{base_url}{pfad}",
                headers={"Authorization": f"Bearer {secret}"},
                params=params,
            )
    except httpx.HTTPError as exc:
        log.warning("kochbuch %s: %s", pfad, exc)
        return None, {"ok": False, "ack": _MIN_FEHLER, "error": str(exc)}

    if r.status_code == 404:
        return None, {"ok": False, "ack": _NICHT_IM_KOCHBUCH}
    if r.status_code in (401, 403):
        log.error("kochbuch %s: %s, Secret falsch?", pfad, r.status_code)
        return None, {
            "ok": False,
            "ack": "Ich komme gerade nicht ins Kochbuch.",
            "error": f"HTTP {r.status_code}",
        }
    if r.status_code != 200:
        log.error("kochbuch %s failed: %s %s", pfad, r.status_code, r.text)
        return None, {
            "ok": False,
            "ack": "Die Suche im Kochbuch hat nicht geklappt.",
            "error": f"HTTP {r.status_code}",
        }
    try:
        daten = r.json()
    except ValueError:
        return None, {"ok": False, "ack": _MIN_FEHLER, "error": "keine gültige Antwort"}
    if not isinstance(daten, dict):
        return None, {"ok": False, "ack": _MIN_FEHLER, "error": "unerwartete Antwort"}
    return daten, None


def _treffer(rezept: dict) -> dict:
    minuten = rezept.get("totalMinutes")
    return {
        "id": rezept.get("id"),
        "titel": rezept.get("title"),
        "minuten": minuten,
        "hauptzutaten": list(rezept.get("mainIngredients") or []),
    }


def _treffer_ergebnis(daten: dict, gesamt: int | None) -> dict:
    """Höchstens MAX_TREFFER Treffer; das Kürzen macht der Code, nicht das Modell."""
    alle = [r for r in (daten.get("recipes") or []) if isinstance(r, dict)]
    gesamt = gesamt if gesamt is not None else len(alle)
    liste = [_treffer(r) for r in alle[:MAX_TREFFER]]
    if not liste:
        return {"ok": True, "gefunden": 0, "rezepte": [], "ack": "Dazu habe ich nichts gefunden."}
    return {"ok": True, "gefunden": gesamt, "rezepte": liste}


async def handle_search_recipes(args: dict, transport=None) -> dict:
    q = str(args.get("q") or "").strip()[:200]
    roh = args.get("filter") or []
    if not isinstance(roh, list):
        roh = [roh]
    filter_ = [f for f in roh if f in FILTER]
    unbekannt = [str(f)[:40] for f in roh if f not in FILTER]
    params: dict = {"limit": MAX_TREFFER}
    if q:
        params["q"] = q
    if filter_:
        params["filter"] = ",".join(filter_)
    daten, fehler = await _kochbuch_get("/api/agent/recipes", params, transport)
    if fehler:
        return fehler
    total = daten.get("total")
    ergebnis = _treffer_ergebnis(daten, total if isinstance(total, int) else None)
    if unbekannt:
        log.warning("kochbuch: unbekannte Filter ignoriert: %s", ", ".join(unbekannt))
        ergebnis["ignorierte_filter"] = unbekannt
        ergebnis["hinweis"] = (
            f"Diese Filter gibt es nicht, sie wurden ignoriert: {', '.join(unbekannt)}. "
            "Die Treffer sind danach nicht gefiltert."
        )
    return ergebnis


async def handle_similar_recipes(args: dict, transport=None) -> dict:
    recipe_id = str(args.get("recipe_id") or "").strip()
    if not recipe_id or "/" in recipe_id or ".." in recipe_id:
        return {"ok": False, "ack": "Zu welchem Rezept soll ich ähnliche suchen?"}
    daten, fehler = await _kochbuch_get(
        f"/api/agent/recipes/{quote(recipe_id, safe='')}/similar", None, transport
    )
    if fehler:
        return fehler
    ergebnis = _treffer_ergebnis(daten, None)
    if not ergebnis["rezepte"]:
        ergebnis["ack"] = "Dazu habe ich nichts Ähnliches gefunden."
    return ergebnis


def _menge_text(amount, unit, name: str) -> str:
    """'300 Gramm Hähnchen', 'Prise Salz' — wie _menge, aber aus der API-Form.

    An amount of 0 leaves just the name: 'Salz', not '0 Prise Salz'.
    """
    try:
        zahl = float(amount)
        zahl = int(zahl) if zahl == int(zahl) else zahl
    except (TypeError, ValueError, OverflowError):
        zahl = None
    if zahl == 0:
        return name
    # Component ingredients carry free-text units ("EL", "g").
    key = str(unit or "").strip().lower()
    einheit = "" if key == "stueck" else spoken_unit(key, zahl, unit or "")
    return " ".join(str(t) for t in (zahl, einheit, name) if t not in (None, ""))


def _zutaten_flach(roh):
    """Prisma form {amount, unit, ingredient: {name}}; amount is a Decimal string."""
    for z in roh or []:
        if isinstance(z, dict) and isinstance(z.get("ingredient"), dict):
            yield z["ingredient"].get("name"), z.get("amount"), z.get("unit")


def _zutaten_komponente(roh):
    """Component form {name, amount?, unit?}, as buildCookView reads it."""
    for z in roh if isinstance(roh, list) else []:
        if isinstance(z, dict):
            yield z.get("name"), z.get("amount"), z.get("unit")


def _schritte_sauber(roh) -> list[str]:
    """Schritte als Texte, getrimmt, leere weg; alles Unlesbare ergibt eine leere Liste."""
    if not isinstance(roh, list):
        return []
    texte = (t.strip() if isinstance(t, str) else str(t).strip() for t in roh if t is not None)
    return [t for t in texte if t]


def _reiter_und_schritte(daten: dict) -> tuple[list[dict], list[str]]:
    """Reiter-Regel wie buildCookView in mise-en-place (src/lib/cook-view.ts).

    Reiter gibt es nur, wenn mindestens zwei Komponenten Schritte haben. Sonst
    gelten die `instructions`, und wenn die leer sind, die Schritte der einzigen
    Komponente mit Schritten. Kaputte Einträge zählen als Komponente ohne Schritte.
    """
    komponenten = daten.get("components")
    mit_schritten = []
    for k in komponenten if isinstance(komponenten, list) else []:
        if not isinstance(k, dict):
            continue
        schritte = _schritte_sauber(k.get("instructions"))
        name = k.get("name")
        if schritte and isinstance(name, str) and name.strip():
            mit_schritten.append(
                {"name": name.strip(), "schritte": schritte, "zutaten": k.get("ingredients")}
            )
    if len(mit_schritten) > 1:
        return mit_schritten, []
    flach = _schritte_sauber(daten.get("instructions"))
    if not flach and mit_schritten:
        flach = mit_schritten[0]["schritte"]
    return [], flach


_NAEHRWERTE = (
    ("caloriesPerServing", "kalorien", "kcal"),
    ("proteinPerServing", "eiweiss", "g"),
    ("fatPerServing", "fett", "g"),
    ("saturatedFatPerServing", "gesaettigte_fettsaeuren", "g"),
    ("carbsPerServing", "kohlenhydrate", "g"),
    ("sugarPerServing", "zucker", "g"),
    ("fiberPerServing", "ballaststoffe", "g"),
)


def _naehrwerte(daten: dict) -> dict:
    """Nährwerte pro Portion mit Einheit; Decimal kommt als String ("285.00").

    Fehlende, null oder unlesbare Werte fallen weg.
    """
    ergebnis = {}
    for feld, name, einheit in _NAEHRWERTE:
        roh = daten.get(feld)
        if roh is None or isinstance(roh, bool):
            continue
        try:
            zahl = float(roh)
        except (TypeError, ValueError):
            continue
        if zahl != zahl or zahl in (float("inf"), float("-inf")):
            continue
        zahl = round(zahl, 1)
        text = str(int(zahl)) if zahl == int(zahl) else str(zahl)
        ergebnis[name] = f"{text} {einheit}"
    return ergebnis


# Scaling for other servings, same arithmetic and rounding as the kitchen
# display (mise-en-place: src/lib/kd-servings.ts and format-amount.ts), so both
# name the same amounts.
_UNSCALED_UNITS = {"prise"}
_HINT_STEPS = (
    "Die Zutatenmengen sind umgerechnet. Mengen, die im Text der Schritte stehen, "
    "sind nicht umgerechnet und gelten für 'rezept_portionen' Portionen."
)
_HINT_NO_BASE = (
    "Nicht umgerechnet: Das Rezept nennt keine brauchbare Portionenzahl. "
    "Die Mengen sind die aus dem Rezept, nicht für die gewünschten Portionen."
)
_HINT_BAD_REQUEST = (
    f"Nicht umgerechnet: 'portionen' muss eine ganze Zahl von 1 bis {MAX_SERVINGS} sein. "
    "Die Mengen sind die aus dem Rezept."
)


def _requested_servings(raw) -> int | None:
    """Whole number from 1 to MAX_SERVINGS; anything else is None."""
    if isinstance(raw, str) and raw.strip().isdecimal() and len(raw.strip()) <= 3:
        raw = int(raw)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    if not 1 <= raw <= MAX_SERVINGS or raw != int(raw):
        return None
    return int(raw)


def _base_servings(raw) -> float | None:
    """The servings the recipe is written for; None if missing, 0 or unreadable."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return raw if math.isfinite(raw) and raw > 0 else None


def _scaled_amount(amount, unit, base: float, servings: int):
    """Amount for `servings`; unreadable amounts are returned unchanged."""
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return amount
    if not math.isfinite(value):
        return amount
    if str(unit or "").strip().lower() not in _UNSCALED_UNITS:
        value = value * servings / base
    # repr() plus half-up is what toLocaleString does; round() would turn
    # 1.005 into 1.0 where the display shows 1,01.
    return float(Decimal(repr(value)).quantize(Decimal("0.01"), ROUND_HALF_UP))


async def handle_read_recipe(args: dict, transport=None) -> dict:
    recipe_id = str(args.get("recipe_id") or "").strip()
    if not recipe_id or "/" in recipe_id or ".." in recipe_id:
        return {"ok": False, "ack": "Welches Rezept soll ich vorlesen?"}
    daten, fehler = await _kochbuch_get(
        f"/api/agent/recipes/{quote(recipe_id, safe='')}", None, transport
    )
    if fehler:
        return fehler
    requested = args.get("portionen")
    servings = _requested_servings(requested)
    base = _base_servings(daten.get("servings"))
    scale = servings is not None and base is not None

    def zutaten_texte(eintraege) -> list[str]:
        """(name, amount, unit) tuples as spoken lines, scaled if requested."""
        texte = []
        for name, amount, unit in eintraege:
            if not name:
                continue
            if scale:
                amount = _scaled_amount(amount, unit, base, servings)
            texte.append(_menge_text(amount, unit, name))
        return texte

    zutaten = zutaten_texte(_zutaten_flach(daten.get("ingredients")))
    minuten = [daten.get("prepTime"), daten.get("cookTime")]
    reiter, schritte = _reiter_und_schritte(daten)
    antwort = {
        "ok": True,
        "titel": daten.get("title"),
        "portionen": daten.get("servings"),
        "minuten": sum(m for m in minuten if isinstance(m, int))
        if all(isinstance(m, int) for m in minuten)
        else None,
        "zutaten": zutaten,
    }
    if reiter:
        antwort["reiter"] = [
            {**r, "zutaten": zutaten_texte(_zutaten_komponente(r["zutaten"]))} for r in reiter
        ]
    else:
        antwort["schritte"] = schritte
    naehrwerte = _naehrwerte(daten)
    if naehrwerte:
        antwort["naehrwerte_pro_portion"] = naehrwerte
    if scale:
        antwort["portionen"] = servings
        antwort["rezept_portionen"] = daten.get("servings")
        if servings != base:
            antwort["hinweis"] = _HINT_STEPS
    elif requested is not None:
        antwort["hinweis"] = _HINT_BAD_REQUEST if servings is None else _HINT_NO_BASE
    return antwort
