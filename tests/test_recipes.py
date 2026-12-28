"""Tests für den Rezept-Agenten, insbesondere das Ändern statt Duplizieren.

Kein Netz: Claude wird über _generate_recipe ersetzt, mise-en-place über
einen httpx.MockTransport.
"""

import json

import httpx
import pytest

from kitelefon.agents import recipes
from kitelefon.agents.recipes import (
    Ingredient,
    Recipe,
    handle_confirm_recipe,
    handle_discard_recipe,
    handle_modify_recipe,
)
from kitelefon.tools import ALL_TOOL_SCHEMAS


def baue_rezept(titel="Gemüse-Couscous", portionen=4, zutaten=("Couscous", "Zucchini")):
    return Recipe(
        title=titel,
        servings=portionen,
        ingredients=[Ingredient(name=n, amount=100, unit="g") for n in zutaten],
        instructions=["Quellen lassen", "Anbraten", "Mischen"],
        tags=["schnell"],
    )


def api_antwort(rezept, **felder):
    """What GET /api/agent/recipes/[id] returns: the Prisma row with relations.

    Shape from mise-en-place (RECIPE_INCLUDE in src/lib/recipes.ts).
    """
    return {
        "id": "abc-123",
        "title": rezept.title,
        "description": rezept.description,
        "servings": rezept.servings,
        "prepTime": rezept.prep_time_minutes,
        "cookTime": rezept.cook_time_minutes,
        "instructions": list(rezept.instructions),
        "components": None,
        "imageUrl": None,
        "source": "ai_generated",
        "language": "de",
        "rating": None,
        "tags": [
            {"recipeId": "abc-123", "tagId": f"t{n}", "tag": {"id": f"t{n}", "name": name}}
            for n, name in enumerate(rezept.tags)
        ],
        "ingredients": [
            {
                "id": f"ri{n}",
                "amount": f"{z.amount:g}",
                "unit": z.unit,
                "position": n,
                "recipeId": "abc-123",
                "ingredientId": f"i{n}",
                "ingredient": {"id": f"i{n}", "name": z.name, "category": z.category},
            }
            for n, z in enumerate(rezept.ingredients)
        ],
        **felder,
    }


@pytest.fixture(autouse=True)
def sauberer_zustand(monkeypatch):
    """Modul-globale Zustände zwischen Tests zurücksetzen."""
    recipes._staende.clear()
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_URL", "https://example.test")
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_SECRET", "geheim")
    yield
    recipes._staende.clear()


def falscher_generator(monkeypatch, rezept):
    """_generate_recipe ersetzen und die gesehenen Prompts sammeln."""
    prompts = []

    async def fake(query: str) -> Recipe:
        prompts.append(query)
        return rezept

    monkeypatch.setattr(recipes, "_generate_recipe", fake)
    return prompts


def test_modify_recipe_steht_im_werkzeugkasten():
    namen = [t["name"] for t in ALL_TOOL_SCHEMAS]
    assert "modify_recipe" in namen
    schema = next(t for t in ALL_TOOL_SCHEMAS if t["name"] == "modify_recipe")
    assert schema["parameters"]["required"] == ["change"]


@pytest.mark.asyncio
async def test_ohne_rezept_gibt_es_nichts_zu_aendern():
    ergebnis = await handle_modify_recipe({"change": "mit Hähnchen"})
    assert ergebnis["ok"] is False


@pytest.mark.asyncio
async def test_leerer_aenderungswunsch_wird_abgewiesen(monkeypatch):
    recipes._stand("telefon").draft = baue_rezept()
    ergebnis = await handle_modify_recipe({"change": "   "})
    assert ergebnis["ok"] is False


@pytest.mark.asyncio
async def test_entwurf_wird_ersetzt_und_nicht_hochgeladen(monkeypatch):
    recipes._stand("telefon").draft = baue_rezept()
    neu = baue_rezept(titel="Couscous mit Hähnchen", zutaten=("Couscous", "Hähnchen"))
    prompts = falscher_generator(monkeypatch, neu)

    # Jeder HTTP-Aufruf wäre hier ein Fehler — ein Entwurf ist noch nichts,
    # was in Mise-en-Place stehen dürfte.
    def keine_anfragen(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unerwartete HTTP-Anfrage: {request.method} {request.url}")

    ergebnis = await handle_modify_recipe(
        {"change": "mit Hähnchen"}, transport=httpx.MockTransport(keine_anfragen)
    )

    assert ergebnis["ok"] is True
    assert ergebnis["gespeichert"] is False
    assert recipes._stand("telefon").draft is neu
    assert "Hähnchen" in prompts[0]
    assert "Gemüse-Couscous" in prompts[0]  # altes Rezept liegt dem Prompt bei


@pytest.mark.asyncio
async def test_confirm_merkt_sich_die_id(monkeypatch):
    recipes._stand("telefon").draft = baue_rezept()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(201, json={"id": "abc-123", "title": "Gemüse-Couscous"})

    ergebnis = await handle_confirm_recipe({}, transport=httpx.MockTransport(handler))

    assert ergebnis["ok"] is True
    assert recipes._stand("telefon").saved is not None
    assert recipes._stand("telefon").saved[0] == "abc-123"
    assert recipes._stand("telefon").draft is None


@pytest.mark.asyncio
async def test_gespeichertes_rezept_wird_per_put_geaendert(monkeypatch):
    alt = baue_rezept()
    recipes._stand("telefon").saved = ("abc-123", alt)
    neu = baue_rezept(titel="Couscous mit Hähnchen", zutaten=("Couscous", "Hähnchen"))
    falscher_generator(monkeypatch, neu)

    gesehen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=api_antwort(alt))
        gesehen["method"] = request.method
        gesehen["url"] = str(request.url)
        gesehen["body"] = json.loads(request.content)
        gesehen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, json={"id": "abc-123", "title": neu.title})

    ergebnis = await handle_modify_recipe(
        {"change": "mit Hähnchen"}, transport=httpx.MockTransport(handler)
    )

    assert ergebnis["ok"] is True
    assert ergebnis["gespeichert"] is True
    # Der eigentliche Punkt: PUT auf die bekannte id, kein zweites POST.
    assert gesehen["method"] == "PUT"
    assert gesehen["url"] == "https://example.test/api/agent/recipes/abc-123"
    assert gesehen["auth"] == "Bearer geheim"
    assert gesehen["body"]["title"] == "Couscous mit Hähnchen"
    assert recipes._stand("telefon").saved == ("abc-123", neu)


@pytest.mark.asyncio
async def test_netzfehler_meldet_sich_ehrlich(monkeypatch):
    recipes._stand("telefon").saved = ("abc-123", baue_rezept())
    falscher_generator(monkeypatch, baue_rezept(titel="Neu"))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=api_antwort(baue_rezept()))
        raise httpx.ConnectError("keine Verbindung")

    ergebnis = await handle_modify_recipe(
        {"change": "mit Hähnchen"}, transport=httpx.MockTransport(handler)
    )
    assert ergebnis["ok"] is False
    assert "antwortet gerade nicht" in ergebnis["ack"]


@pytest.mark.asyncio
async def test_entwurf_hat_vorrang_vor_gespeichertem(monkeypatch):
    """Nach dem Speichern ein neuer Vorschlag: die Änderung trifft den Entwurf."""
    recipes._stand("telefon").saved = ("alt-1", baue_rezept(titel="Altes"))
    recipes._stand("telefon").draft = baue_rezept(titel="Neuer Entwurf")
    prompts = falscher_generator(monkeypatch, baue_rezept(titel="Neuer Entwurf, geändert"))

    def keine_anfragen(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Entwurf darf nichts hochladen")

    ergebnis = await handle_modify_recipe(
        {"change": "schärfer"}, transport=httpx.MockTransport(keine_anfragen)
    )

    assert ergebnis["gespeichert"] is False
    assert "Neuer Entwurf" in prompts[0]
    assert "Altes" not in prompts[0]


@pytest.mark.asyncio
async def test_discard_vergisst_auch_das_gespeicherte(monkeypatch):
    recipes._stand("telefon").saved = ("abc-123", baue_rezept())
    await handle_discard_recipe({})
    assert recipes._stand("telefon").saved is None


# --- Telefon und Werkzeug-Dienst haben je ihren Stand (#95) --------------


def _post_ok(id_="tel-1"):
    gesehen = []

    def handler(request: httpx.Request) -> httpx.Response:
        gesehen.append((request.method, json.loads(request.content)["title"]))
        return httpx.Response(201, json={"id": id_})

    return gesehen, httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_telefon_und_dienst_ueberschreiben_sich_nicht(monkeypatch):
    falscher_generator(monkeypatch, baue_rezept(titel="Telefon-Rezept"))
    await recipes.handle_suggest_recipe({"query": "x"})
    falscher_generator(monkeypatch, baue_rezept(titel="Dienst-Rezept"))
    await recipes.handle_suggest_recipe({"query": "y"}, aufrufer=recipes.DIENST)

    assert recipes._stand("telefon").draft.title == "Telefon-Rezept"
    assert recipes._stand("dienst").draft.title == "Dienst-Rezept"


@pytest.mark.asyncio
async def test_confirm_am_telefon_speichert_nur_das_eigene_rezept():
    recipes._stand("telefon").draft = baue_rezept(titel="Telefon-Rezept")
    recipes._stand("dienst").draft = baue_rezept(titel="Dienst-Rezept")
    gesehen, transport = _post_ok()

    ergebnis = await handle_confirm_recipe({}, transport=transport)

    assert ergebnis["ok"] is True
    assert gesehen == [("POST", "Telefon-Rezept")]
    assert recipes._stand("telefon").draft is None
    assert recipes._stand("dienst").draft.title == "Dienst-Rezept"  # unberührt
    assert recipes._stand("dienst").saved is None


@pytest.mark.asyncio
async def test_dienst_hat_ohne_eigenen_entwurf_nichts_zu_speichern_oder_aendern():
    recipes._stand("telefon").draft = baue_rezept()
    assert (await handle_confirm_recipe({}, aufrufer=recipes.DIENST))["ok"] is False
    assert (await handle_modify_recipe({"change": "x"}, aufrufer=recipes.DIENST))["ok"] is False


@pytest.mark.asyncio
async def test_discard_am_telefon_laesst_den_dienst_in_ruhe():
    recipes._stand("telefon").draft = baue_rezept(titel="A")
    recipes._stand("dienst").draft = baue_rezept(titel="B")
    recipes._stand("dienst").saved = ("d-1", baue_rezept(titel="B"))
    await handle_discard_recipe({})
    assert recipes._stand("telefon").draft is None
    assert recipes._stand("dienst").draft.title == "B"
    assert recipes._stand("dienst").saved is not None


@pytest.mark.asyncio
async def test_call_manager_gibt_dem_dienst_seinen_stand(monkeypatch):
    """werkzeug_ausfuehren (Dienst) und _tool_handler (Telefon) trennen sich."""
    from types import SimpleNamespace

    from kitelefon.call_manager import CallManager

    falscher_generator(monkeypatch, baue_rezept(titel="Dienst-Rezept"))
    cm = SimpleNamespace()  # _tool_handler braucht fuer Rezepte nichts vom Manager
    await CallManager.werkzeug_ausfuehren(
        SimpleNamespace(
            _tool_handler=lambda n, a, aufrufer="telefon": CallManager._tool_handler(
                cm, n, a, aufrufer
            )
        ),
        "suggest_recipe",
        {"query": "x"},
    )
    assert recipes._stand("dienst").draft.title == "Dienst-Rezept"
    assert recipes._stand("telefon").draft is None


# --- Verwerfen/Bestätigen während der Generierung (#95) ------------------


def _bremse(monkeypatch, rezept, eingriff):
    """_generate_recipe, das mitten im Aufruf etwas anderes passieren lässt."""

    async def fake(query: str) -> Recipe:
        await eingriff()
        return rezept

    monkeypatch.setattr(recipes, "_generate_recipe", fake)


@pytest.mark.asyncio
async def test_discard_waehrend_modify_belebt_den_entwurf_nicht_wieder(monkeypatch):
    recipes._stand("telefon").draft = baue_rezept()
    _bremse(monkeypatch, baue_rezept(titel="Neu"), lambda: handle_discard_recipe({}))

    ergebnis = await handle_modify_recipe({"change": "mit Hähnchen"})

    assert ergebnis["ok"] is False
    assert "verworfen" in ergebnis["ack"]
    assert recipes._stand("telefon").draft is None
    assert recipes._stand("telefon").saved is None


@pytest.mark.asyncio
async def test_discard_waehrend_modify_eines_gespeicherten_legt_nichts_an(monkeypatch):
    recipes._stand("telefon").saved = ("abc-123", baue_rezept())
    _bremse(monkeypatch, baue_rezept(titel="Neu"), lambda: handle_discard_recipe({}))

    def nur_lesen(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET", f"unerwartete HTTP-Anfrage: {request.method}"
        return httpx.Response(200, json=api_antwort(baue_rezept()))

    ergebnis = await handle_modify_recipe({"change": "x"}, transport=httpx.MockTransport(nur_lesen))

    assert ergebnis["ok"] is False
    assert recipes._stand("telefon").saved is None
    assert recipes._stand("telefon").draft is None


@pytest.mark.asyncio
async def test_confirm_waehrend_modify_aendert_das_gespeicherte_statt_ein_zweites(monkeypatch):
    recipes._stand("telefon").draft = baue_rezept(titel="Alt")
    neu = baue_rezept(titel="Neu")
    gesehen = []

    def handler(request: httpx.Request) -> httpx.Response:
        gesehen.append(request.method)
        return httpx.Response(201 if request.method == "POST" else 200, json={"id": "abc-123"})

    transport = httpx.MockTransport(handler)
    _bremse(monkeypatch, neu, lambda: handle_confirm_recipe({}, transport=transport))

    ergebnis = await handle_modify_recipe({"change": "x"}, transport=transport)

    assert gesehen == ["POST", "PUT"]  # kein zweites POST
    assert ergebnis["ok"] is True
    assert ergebnis["gespeichert"] is True
    assert recipes._stand("telefon").saved == ("abc-123", neu)
    assert recipes._stand("telefon").draft is None


@pytest.mark.asyncio
async def test_neuer_vorschlag_waehrend_modify_wird_nicht_ueberschrieben(monkeypatch):
    recipes._stand("telefon").draft = baue_rezept(titel="Alt")
    anderes = baue_rezept(titel="Ganz anderes")

    async def neuer_vorschlag():
        recipes._stand("telefon").draft = anderes

    _bremse(monkeypatch, baue_rezept(titel="Neu"), neuer_vorschlag)
    ergebnis = await handle_modify_recipe({"change": "x"})

    assert ergebnis["ok"] is False
    assert recipes._stand("telefon").draft is anderes


@pytest.mark.asyncio
async def test_discard_waehrend_confirm_wirft_nicht(monkeypatch):
    recipes._stand("telefon").draft = baue_rezept()

    def handler(request: httpx.Request) -> httpx.Response:
        recipes._stand("telefon").draft = None  # wie ein discard mitten im POST
        return httpx.Response(201, json={"id": "abc-123"})

    ergebnis = await handle_confirm_recipe({}, transport=httpx.MockTransport(handler))
    assert ergebnis["ok"] is True  # vorher AttributeError auf None.title


# --- Das Rezept muss beim Modell ankommen ------------------------------


def _rezept(**kw):
    from kitelefon.agents.recipes import Ingredient, Recipe

    vorgabe = dict(
        title="Panisse aus der Provence",
        servings=4,
        ingredients=[
            Ingredient(name="Kichererbsenmehl", amount=250, unit="g"),
            Ingredient(name="Wasser", amount=750, unit="ml"),
            Ingredient(name="Eier", amount=2, unit="stueck"),
        ],
        instructions=["Wasser aufkochen.", "Mehl einrühren.", "Goldbraun braten."],
    )
    vorgabe.update(kw)
    return Recipe(**vorgabe)


@pytest.mark.asyncio
async def test_vorschlag_liefert_mengen_und_schritte(monkeypatch):
    """Bis 2026-08-08 bekam die KI nur die Zusammenfassung. Auf "lies die
    Schritte vor" blieb ihr deshalb nur, sie zu erfinden — Jean-Luc
    spuelte Kichererbsen, die im Rezept gar nicht vorkamen."""

    async def erzeuge(query):
        return _rezept()

    monkeypatch.setattr(recipes, "_generate_recipe", erzeuge)

    ergebnis = await recipes.handle_suggest_recipe({"query": "Panisse"})

    assert ergebnis["schritte"] == ["Wasser aufkochen.", "Mehl einrühren.", "Goldbraun braten."]
    assert "250 Gramm Kichererbsenmehl" in ergebnis["zutaten"]
    assert "750 Milliliter Wasser" in ergebnis["zutaten"]
    assert ergebnis["portionen"] == 4


@pytest.mark.asyncio
async def test_mengen_sind_vorlesbar_nicht_maschinenlesbar(monkeypatch):
    """'200.0 g' liest sich am Telefon schlecht; Stueck braucht gar keine
    Einheit."""

    async def erzeuge(query):
        return _rezept()

    monkeypatch.setattr(recipes, "_generate_recipe", erzeuge)

    zutaten = (await recipes.handle_suggest_recipe({"query": "x"}))["zutaten"]

    assert "2 Eier" in zutaten  # kein "2 Stück Eier"
    assert not any(".0" in z for z in zutaten)


@pytest.mark.asyncio
async def test_auch_nach_dem_aendern_liegen_die_details_bei(monkeypatch):
    """Gerade nach einer Aenderung fragt man nach — dann muessen die
    neuen Mengen mitkommen, nicht die alten."""

    async def erzeuge(query):
        return _rezept()

    async def aendere(recipe, change):
        return _rezept(title="Panisse ohne Ei", instructions=["Nur Mehl und Wasser verrühren."])

    monkeypatch.setattr(recipes, "_generate_recipe", erzeuge)
    await recipes.handle_suggest_recipe({"query": "Panisse"})

    async def erzeuge2(query):
        return _rezept(title="Panisse ohne Ei", instructions=["Nur Mehl und Wasser verrühren."])

    monkeypatch.setattr(recipes, "_generate_recipe", erzeuge2)

    ergebnis = await recipes.handle_modify_recipe({"change": "ohne Ei"})

    assert ergebnis["gespeichert"] is False
    assert ergebnis["schritte"] == ["Nur Mehl und Wasser verrühren."]


async def test_abgelehntes_rezept_legt_das_gespraech_nicht_lahm(monkeypatch):
    """Opus 5.5 kann ablehnen, dann ist parsed_output leer (Modellwechsel 14.11.2026)."""
    from types import SimpleNamespace

    from kitelefon.agents import recipes

    class _Abgelehnt:
        async def parse(self, **kwargs):
            return SimpleNamespace(stop_reason="refusal", parsed_output=None)

    monkeypatch.setattr(
        recipes, "_get_client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=_Abgelehnt()))
    )
    ergebnis = await recipes.handle_suggest_recipe({"query": "Kichererbsen mit Spinat"})
    assert ergebnis["ok"] is False


@pytest.mark.asyncio
async def test_ungueltige_modellantwort_legt_das_gespraech_nicht_lahm(monkeypatch):
    """Abgeschnittenes oder regelwidriges JSON wirft ValidationError aus messages.parse."""
    from types import SimpleNamespace

    from kitelefon.agents import recipes

    class _Kaputt:
        async def parse(self, **kwargs):
            recipes.Recipe.model_validate_json('{"title": "x"')  # wirft ValidationError

    monkeypatch.setattr(
        recipes, "_get_client", lambda: SimpleNamespace(beta=SimpleNamespace(messages=_Kaputt()))
    )
    ergebnis = await recipes.handle_suggest_recipe({"query": "Kichererbsen mit Spinat"})
    assert ergebnis["ok"] is False


# --- Einheit Handvoll (#4) ------------------------------------------------


def test_handvoll_wird_als_einheit_angenommen():
    from kitelefon.agents.recipes import Ingredient

    assert Ingredient(name="Parmesan", amount=2, unit="handvoll").unit == "handvoll"


@pytest.mark.asyncio
async def test_handvoll_wird_vorgelesen(monkeypatch):
    """Handvoll hat keinen Plural: 'zwei Handvoll Parmesan'."""
    from kitelefon.agents.recipes import Ingredient

    async def erzeuge(query):
        return _rezept(ingredients=[Ingredient(name="Parmesan", amount=2, unit="handvoll")])

    monkeypatch.setattr(recipes, "_generate_recipe", erzeuge)

    zutaten = (await recipes.handle_suggest_recipe({"query": "x"}))["zutaten"]

    assert zutaten == ["2 Handvoll Parmesan"]


def test_einheiten_stimmen_ueberall_ueberein():
    """Die Einheitenliste steht an vier Stellen: Literal, Prompt,
    Sprechformen und das Werkzeug fuer die Einkaufsliste. Fehlt eine
    Einheit an einer Stelle, kann das Telefon sie nicht benutzen (#4)."""
    import typing

    from kitelefon.tools import ADD_SHOPPING_ITEM_TOOL_SCHEMA

    einheiten = set(recipes.EINHEITEN)
    werkzeug = ADD_SHOPPING_ITEM_TOOL_SCHEMA["parameters"]["properties"]["unit"]["enum"]

    assert "handvoll" in einheiten
    assert len(recipes.EINHEITEN) == len(einheiten)
    assert set(typing.get_args(recipes.UNITS)) == einheiten
    assert tuple(werkzeug) == recipes.EINHEITEN
    assert set(recipes._EINHEIT_LANG) == einheiten
    for einheit in einheiten:
        assert einheit in recipes.SYSTEM_PROMPT


# --- Sprigs and stalks (#140) -------------------------------------------------


@pytest.mark.parametrize("unit", ["zweig", "stiel"])
def test_sprig_units_accepted_by_recipe_schema_and_shopping_tool(unit):
    from kitelefon.tools import ADD_SHOPPING_ITEM_TOOL_SCHEMA

    assert recipes.Ingredient(name="Thymian", amount=4, unit=unit).unit == unit
    assert unit in ADD_SHOPPING_ITEM_TOOL_SCHEMA["parameters"]["properties"]["unit"]["enum"]


SPRIG_CASES = [
    (1, "zweig", "Rosmarin", "1 Zweig Rosmarin"),
    (4, "zweig", "Thymian", "4 Zweige Thymian"),
    (1.5, "zweig", "Thymian", "1.5 Zweige Thymian"),
    (1, "stiel", "Petersilie", "1 Stiel Petersilie"),
    (4, "stiel", "Petersilie", "4 Stiele Petersilie"),
    (2, "bund", "Minze", "2 Bund Minze"),
    (1, "dose", "Tomaten", "1 Dose Tomaten"),
    (2, "dose", "Tomaten", "2 Dosen Tomaten"),
    (1, "packung", "Feta", "1 Packung Feta"),
    (3, "packung", "Feta", "3 Packungen Feta"),
    (1, "prise", "Salz", "1 Prise Salz"),
    (2, "prise", "Salz", "2 Prisen Salz"),
]


@pytest.mark.parametrize("amount, unit, name, spoken", SPRIG_CASES)
def test_sprig_units_read_aloud_in_new_recipes(amount, unit, name, spoken):
    recipe = _rezept(ingredients=[recipes.Ingredient(name=name, amount=amount, unit=unit)])
    assert recipes._details(recipe)["zutaten"] == [spoken]


@pytest.mark.asyncio
@pytest.mark.parametrize("amount, unit, name, spoken", SPRIG_CASES)
async def test_sprig_units_read_aloud_from_cookbook(amount, unit, name, spoken):
    e = await _lesen_fuer(4, _zutat(str(amount), unit, name))
    assert e["zutaten"] == [spoken]


@pytest.mark.asyncio
async def test_sprig_plural_follows_scaled_amount():
    e = await _lesen_fuer(2, _zutat("2", "zweig", "Rosmarin"), _zutat("4", "stiel", "Dill"))
    assert e["zutaten"] == ["1 Zweig Rosmarin", "2 Stiele Dill"]


# --- Kochbuch durchsuchen (#39) -----------------------------------------------
# Antwortform nach docs/agent-api.md in mise-en-place.

KURZFORM = {
    "id": "8c1f",
    "title": "Coq au Riesling",
    "mainIngredients": ["Hähnchen", "Kartoffel"],
    "totalMinutes": 90,
    "servings": 4,
}


def _kurz(i):
    return {**KURZFORM, "id": f"id{i}", "title": f"Rezept {i}"}


def _antwort(status, body):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body)

    return httpx.MockTransport(handler), seen


@pytest.mark.asyncio
async def test_suche_vertrag_und_anfrage():
    transport, seen = _antwort(200, {"total": 1, "recipes": [KURZFORM]})

    ergebnis = await recipes.handle_search_recipes(
        {"q": "Hähnchen", "filter": ["quick", "vegan"]}, transport=transport
    )

    r = seen[0]
    assert r.method == "GET" and r.url.path == "/api/agent/recipes"
    assert r.headers["authorization"] == "Bearer geheim"
    assert r.url.params["q"] == "Hähnchen"
    assert r.url.params["filter"] == "quick"  # unbekannter Filter fliegt raus
    assert ergebnis == {
        "ok": True,
        "gefunden": 1,
        "rezepte": [
            {
                "id": "8c1f",
                "titel": "Coq au Riesling",
                "minuten": 90,
                "hauptzutaten": ["Hähnchen", "Kartoffel"],
            }
        ],
        "ignorierte_filter": ["vegan"],
        "hinweis": (
            "Diese Filter gibt es nicht, sie wurden ignoriert: vegan. "
            "Die Treffer sind danach nicht gefiltert."
        ),
    }


@pytest.mark.asyncio
async def test_suche_kuerzt_auf_drei_im_code():
    # Auch wenn die API mehr liefert: das Modell sieht höchstens drei.
    transport, seen = _antwort(200, {"total": 12, "recipes": [_kurz(i) for i in range(5)]})

    ergebnis = await recipes.handle_search_recipes({"q": "Curry"}, transport=transport)

    assert len(ergebnis["rezepte"]) == 3
    assert ergebnis["gefunden"] == 12
    assert seen[0].url.params["limit"] == "3"


@pytest.mark.asyncio
async def test_suche_ohne_treffer_ist_kein_fehler():
    transport, _ = _antwort(200, {"total": 0, "recipes": []})

    ergebnis = await recipes.handle_search_recipes({"q": "Quitte"}, transport=transport)

    assert ergebnis["ok"] is True and ergebnis["rezepte"] == []
    assert ergebnis["ack"]


@pytest.mark.asyncio
async def test_suche_totalMinutes_null_bleibt_null():
    transport, _ = _antwort(200, {"total": 1, "recipes": [{**KURZFORM, "totalMinutes": None}]})

    ergebnis = await recipes.handle_search_recipes({}, transport=transport)

    assert ergebnis["rezepte"][0]["minuten"] is None


@pytest.mark.asyncio
async def test_aehnliche_vertrag_mit_shared_und_kuerzung():
    body = {"recipes": [{**_kurz(i), "shared": ["Hähnchen"]} for i in range(5)]}
    transport, seen = _antwort(200, body)

    ergebnis = await recipes.handle_similar_recipes({"recipe_id": "abc"}, transport=transport)

    assert seen[0].url.path == "/api/agent/recipes/abc/similar"
    assert [r["id"] for r in ergebnis["rezepte"]] == ["id0", "id1", "id2"]


@pytest.mark.asyncio
async def test_aehnliche_404():
    transport, _ = _antwort(404, {"error": "Not found"})

    ergebnis = await recipes.handle_similar_recipes({"recipe_id": "weg"}, transport=transport)

    assert ergebnis["ok"] is False and "nicht" in ergebnis["ack"]


@pytest.mark.asyncio
async def test_rezept_lesen():
    body = {
        "id": "abc",
        "title": "Curry",
        "servings": 2,
        "prepTime": 10,
        "cookTime": 15,
        "instructions": ["Anbraten", "Kokosmilch dazu"],
        "ingredients": [
            {
                "id": "x1",
                "amount": "300",
                "unit": "g",
                "ingredientId": "i1",
                "ingredient": {"id": "i1", "name": "Hähnchen"},
            },
            {
                "id": "x2",
                "amount": "0.5",
                "unit": "l",
                "ingredientId": "i2",
                "ingredient": {"id": "i2", "name": "Kokosmilch"},
            },
            {
                "id": "x3",
                "amount": "2.00",
                "unit": "stueck",
                "ingredientId": "i3",
                "ingredient": {"id": "i3", "name": "Zwiebeln"},
            },
        ],
    }
    transport, seen = _antwort(200, body)

    ergebnis = await recipes.handle_read_recipe({"recipe_id": "abc"}, transport=transport)

    assert seen[0].url.path == "/api/agent/recipes/abc"
    assert ergebnis["titel"] == "Curry" and ergebnis["minuten"] == 25
    assert ergebnis["zutaten"] == ["300 Gramm Hähnchen", "0.5 Liter Kokosmilch", "2 Zwiebeln"]
    assert ergebnis["schritte"] == ["Anbraten", "Kokosmilch dazu"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler,args",
    [
        (recipes.handle_search_recipes, {"q": "x"}),
        (recipes.handle_similar_recipes, {"recipe_id": "a"}),
        (recipes.handle_read_recipe, {"recipe_id": "a"}),
    ],
)
@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_fehlerstatus_geben_kurzes_ergebnis(handler, args, status):
    transport, _ = _antwort(status, {"error": "x"})

    ergebnis = await handler(args, transport=transport)

    assert ergebnis["ok"] is False and ergebnis["ack"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "handler,args",
    [
        (recipes.handle_search_recipes, {"q": "x"}),
        (recipes.handle_similar_recipes, {"recipe_id": "a"}),
        (recipes.handle_read_recipe, {"recipe_id": "a"}),
    ],
)
async def test_timeout_und_fehlende_konfiguration(handler, args, monkeypatch):
    def handler_timeout(request):
        raise httpx.ReadTimeout("zu langsam")

    ergebnis = await handler(args, transport=httpx.MockTransport(handler_timeout))
    assert ergebnis["ok"] is False and "antwortet gerade nicht" in ergebnis["ack"]

    monkeypatch.delenv("KITELEFON_MISE_EN_PLACE_SECRET")
    ergebnis = await handler(args, transport=httpx.MockTransport(handler_timeout))
    assert ergebnis["ok"] is False and "nicht konfiguriert" in ergebnis["ack"]


@pytest.mark.asyncio
async def test_fehlende_id_wird_zurueckgefragt():
    assert (await recipes.handle_read_recipe({}))["ok"] is False
    assert (await recipes.handle_similar_recipes({"recipe_id": "a/../b"}))["ok"] is False


def test_kochbuch_werkzeuge_im_schema_und_bei_elektra():
    from kitelefon.werkzeugdienst import FERN_WERKZEUGE

    namen = {s["name"] for s in ALL_TOOL_SCHEMAS}
    for name in ("search_recipes", "similar_recipes", "read_recipe"):
        assert name in namen
        assert name in FERN_WERKZEUGE


def test_read_recipe_beschreibung_nennt_zutaten_mengen_schritte_und_kochbeginn():
    """Issue #65: Das Modell darf Mengen und Schritte nicht aus dem Kopf nennen."""
    beschreibung = next(s for s in ALL_TOOL_SCHEMAS if s["name"] == "read_recipe")["description"]
    for anlass in ("Zutaten", "Mengen", "Schritte", "Kochen anfangen"):
        assert anlass in beschreibung
    assert "NUR" not in beschreibung
    assert "bloßen Suche" in beschreibung


def test_rollentext_sperrt_read_recipe_nicht_mehr_auf_ausdruecklich():
    from kitelefon.roles import RECIPES_SUFFIX

    assert "ausdrücklich hören" not in RECIPES_SUFFIX
    assert "zuerst read_recipe" in RECIPES_SUFFIX


@pytest.mark.asyncio
async def test_call_manager_leitet_die_werkzeuge_weiter(monkeypatch):
    import kitelefon.call_manager as cm

    gesehen = []

    async def fake(args):
        gesehen.append(args)
        return {"ok": True}

    for n in ("handle_search_recipes", "handle_similar_recipes", "handle_read_recipe"):
        monkeypatch.setattr(cm, n, fake)
    manager = object.__new__(cm.CallManager)
    for name in ("search_recipes", "similar_recipes", "read_recipe"):
        assert (await manager._tool_handler(name, {"x": name}))["ok"] is True
    assert len(gesehen) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [recipes.handle_read_recipe, recipes.handle_similar_recipes])
async def test_recipe_id_wird_url_kodiert(handler):
    transport, seen = _antwort(200, {"recipes": []})

    await handler({"recipe_id": "a?b#c"}, transport=transport)

    url = seen[0].url
    assert url.raw_path.startswith(b"/api/agent/recipes/a%3Fb%23c")
    assert not url.query


def _rezept_mit(**felder):
    return {
        "id": "abc",
        "title": "T",
        "servings": 2,
        "prepTime": 1,
        "cookTime": 1,
        "ingredients": [],
        **felder,
    }


async def _lesen(body):
    transport, _ = _antwort(200, body)
    return await recipes.handle_read_recipe({"recipe_id": "abc"}, transport=transport)


@pytest.mark.asyncio
async def test_rezept_ohne_components_bleibt_wie_es_war():
    e = await _lesen(_rezept_mit(instructions=["A", "B"]))
    assert e["schritte"] == ["A", "B"] and "reiter" not in e
    e = await _lesen(_rezept_mit(instructions=["A"], components=None))
    assert e["schritte"] == ["A"]


@pytest.mark.asyncio
async def test_zwei_komponenten_mit_schritten_geben_reiter_ohne_schritte():
    e = await _lesen(
        _rezept_mit(
            instructions=["flach"],
            components=[
                {"name": "Hähnchen", "ingredients": [], "instructions": ["a", "b"]},
                {"name": "Dressing", "ingredients": [], "instructions": ["c"]},
            ],
        )
    )
    assert e["reiter"] == [
        {"name": "Hähnchen", "schritte": ["a", "b"], "zutaten": []},
        {"name": "Dressing", "schritte": ["c"], "zutaten": []},
    ]
    assert "schritte" not in e
    assert e["titel"] == "T" and e["portionen"] == 2 and e["minuten"] == 2 and e["zutaten"] == []


@pytest.mark.asyncio
async def test_eine_komponente_mit_schritten_und_leere_instructions_rueckfall():
    e = await _lesen(
        _rezept_mit(
            instructions=[],
            components=[
                {"name": "Soße", "ingredients": [], "instructions": ["x", "y"]},
                {"name": "Beilage", "ingredients": [], "instructions": []},
            ],
        )
    )
    assert e["schritte"] == ["x", "y"] and "reiter" not in e
    # Mit gefüllten instructions gelten die, nicht die Komponente.
    e = await _lesen(
        _rezept_mit(
            instructions=["flach"],
            components=[{"name": "Soße", "ingredients": [], "instructions": ["x"]}],
        )
    )
    assert e["schritte"] == ["flach"]


@pytest.mark.asyncio
async def test_schritte_werden_getrimmt_und_leere_entfallen():
    e = await _lesen(
        _rezept_mit(
            instructions=["  a ", "", "   "],
            components=[
                {"name": "A", "ingredients": [], "instructions": [" ", ""]},
                {"name": "B", "ingredients": [], "instructions": ["  b  ", " "]},
            ],
        )
    )
    # Nur B hat Schritte: kein Reiter, flache Schritte getrimmt.
    assert e["schritte"] == ["a"] and "reiter" not in e
    e = await _lesen(
        _rezept_mit(
            instructions=[],
            components=[
                {"name": "A", "ingredients": [], "instructions": [" p "]},
                {"name": "B", "ingredients": [], "instructions": ["  q  ", " "]},
            ],
        )
    )
    assert [(r["name"], r["schritte"]) for r in e["reiter"]] == [("A", ["p"]), ("B", ["q"])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "components",
    [
        "kaputt",
        {"name": "x"},
        [
            None,
            5,
            "x",
            {"instructions": ["ohne Namen"]},
            {"name": "L", "instructions": "text"},
            {"name": "M"},
            {"name": "N", "instructions": None},
        ],
    ],
)
async def test_kaputte_components_stuerzen_nicht_ab(components):
    e = await _lesen(_rezept_mit(instructions=["A"], components=components))
    assert e["ok"] is True and e["schritte"] == ["A"] and "reiter" not in e


def test_read_recipe_beschreibung_nennt_reiter_zaehlung():
    beschreibung = next(s for s in ALL_TOOL_SCHEMAS if s["name"] == "read_recipe")["description"]
    assert (
        "Reitern" in beschreibung
        and "ab 1" in beschreibung
        and "<Reiter>, Schritt n" in beschreibung
    )


@pytest.mark.asyncio
async def test_read_recipe_gibt_naehrwerte_pro_portion_aus():
    e = await _lesen(
        _rezept_mit(
            instructions=["A"],
            caloriesPerServing=285,
            proteinPerServing="14.20",
            fatPerServing=None,
            carbsPerServing="not-a-number",
            fiberPerServing="0",
        )
    )
    assert e["naehrwerte_pro_portion"] == {
        "kalorien": "285 kcal",
        "eiweiss": "14.2 g",
        "ballaststoffe": "0 g",
    }


@pytest.mark.asyncio
async def test_read_recipe_ohne_naehrwerte_hat_keine_naehrwertzeile():
    e = await _lesen(_rezept_mit(instructions=["A"], caloriesPerServing=None))
    assert "naehrwerte_pro_portion" not in e
    e = await _lesen(_rezept_mit(instructions=["A"]))
    assert "naehrwerte_pro_portion" not in e


# --- read_recipe with other servings (#82) ----------------------------------


def _zutat(amount, unit="g", name="X"):
    return {"amount": amount, "unit": unit, "ingredient": {"name": name}}


async def _lesen_fuer(portionen, *zutaten, servings=4, **felder):
    body = _rezept_mit(
        instructions=["300 g Reis kochen"],
        ingredients=list(zutaten),
        servings=servings,
        **felder,
    )
    transport, _ = _antwort(200, body)
    args = {"recipe_id": "abc", "portionen": portionen}
    return await recipes.handle_read_recipe(args, transport=transport)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "portionen, erwartet",
    [
        (8, ["600 Gramm Reis", "6 Eier", "1 Prise Salz", "Pfeffer"]),
        (2, ["150 Gramm Reis", "1.5 Eier", "1 Prise Salz", "Pfeffer"]),
        (1, ["75 Gramm Reis", "0.75 Eier", "1 Prise Salz", "Pfeffer"]),
    ],
)
async def test_read_recipe_scales_up_and_down(portionen, erwartet):
    e = await _lesen_fuer(
        portionen,
        _zutat("300", name="Reis"),
        _zutat("3", "stueck", "Eier"),
        _zutat("1", "prise", "Salz"),
        _zutat("0", name="Pfeffer"),
    )
    assert e["zutaten"] == erwartet
    assert e["portionen"] == portionen and e["rezept_portionen"] == 4
    assert "Schritte" in e["hinweis"] and "nicht umgerechnet" in e["hinweis"]
    assert e["schritte"] == ["300 g Reis kochen"]


@pytest.mark.asyncio
async def test_read_recipe_same_servings_needs_no_hint():
    e = await _lesen_fuer(4, _zutat("300"))
    assert e["zutaten"] == ["300 Gramm X"] and e["rezept_portionen"] == 4
    assert "hinweis" not in e


# (amount, recipe servings, wanted servings, result); the results come from
# scaleAmount + formatAmount(..., "en") of mise-en-place, run in Node.
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "amount, basis, portionen, erwartet",
    [
        ("1", 4, 3, "0.75"),
        ("1", 3, 1, "0.33"),
        ("2", 3, 1, "0.67"),
        ("2.01", 2, 1, "1.01"),  # 1.005: round() would give 1.0
        ("0.25", 2, 1, "0.13"),  # 0.125: half up, not half even
        ("0.35", 2, 1, "0.18"),
        ("5.35", 2, 1, "2.68"),
        ("0.1", 1, 3, "0.3"),
        ("1000", 4, 6, "1500"),
        ("1", 100, 1, "0.01"),
        ("250", 6, 7, "291.67"),
    ],
)
async def test_read_recipe_rounds_like_the_kitchen_display(amount, basis, portionen, erwartet):
    e = await _lesen_fuer(portionen, _zutat(amount), servings=basis)
    assert e["zutaten"] == [f"{erwartet} Gramm X"]


@pytest.mark.asyncio
async def test_read_recipe_leaves_missing_amounts_alone():
    e = await _lesen_fuer(8, _zutat(None), _zutat("etwas"))
    assert e["zutaten"] == ["Gramm X", "Gramm X"]


@pytest.mark.asyncio
@pytest.mark.parametrize("servings", [None, 0, -2, "vier", True])
async def test_read_recipe_without_base_servings_does_not_scale(servings):
    e = await _lesen_fuer(8, _zutat("300"), servings=servings)
    assert e["ok"] is True and e["zutaten"] == ["300 Gramm X"]
    assert e["portionen"] == servings and "rezept_portionen" not in e
    assert e["hinweis"].startswith("Nicht umgerechnet")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "portionen", [0, -1, 101, 10**400, 2.5, float("inf"), float("nan"), "sechs", "", True, [6]]
)
async def test_read_recipe_rejects_unusable_portionen(portionen):
    e = await _lesen_fuer(portionen, _zutat("300"))
    assert e["ok"] is True and e["zutaten"] == ["300 Gramm X"]
    assert e["portionen"] == 4 and "rezept_portionen" not in e
    assert e["hinweis"].startswith("Nicht umgerechnet")


@pytest.mark.asyncio
@pytest.mark.parametrize("portionen", [8.0, "8"])
async def test_read_recipe_accepts_whole_number_in_other_form(portionen):
    e = await _lesen_fuer(portionen, _zutat("300"))
    assert e["zutaten"] == ["600 Gramm X"] and e["portionen"] == 8


@pytest.mark.asyncio
async def test_read_recipe_without_portionen_is_unchanged():
    body = _rezept_mit(
        instructions=["A"],
        servings=3,
        ingredients=[_zutat("1.005"), _zutat("300", "stueck", "Eier")],
    )
    erwartet = {
        "ok": True,
        "titel": "T",
        "portionen": 3,
        "minuten": 2,
        "zutaten": ["1.005 Gramm X", "300 Eier"],
        "schritte": ["A"],
    }
    assert json.dumps(await _lesen(body)) == json.dumps(erwartet)
    transport, _ = _antwort(200, body)
    args = {"recipe_id": "abc", "portionen": None}
    e = await recipes.handle_read_recipe(args, transport=transport)
    assert json.dumps(e) == json.dumps(erwartet)


def test_read_recipe_schema_has_optional_portionen():
    schema = next(s for s in ALL_TOOL_SCHEMAS if s["name"] == "read_recipe")["parameters"]
    feld = schema["properties"]["portionen"]
    assert (feld["type"], feld["minimum"], feld["maximum"]) == ("integer", 1, 100)
    assert "portionen" not in schema["required"]


# --- changing a saved recipe: omitted and removed fields (mise-en-place#403) ---


def _voll(**felder):
    werte = dict(
        title="Couscous",
        description="Sommerlich",
        servings=6,
        prep_time_minutes=10,
        cook_time_minutes=0,
        ingredients=[Ingredient(name="Couscous", amount=100, unit="g")],
        instructions=["Mischen"],
        tags=["schnell"],
    )
    return Recipe(**{**werte, **felder})


def _antwort_des_modells(**felder) -> Recipe:
    """Parsed from JSON like the SDK does it, so only these keys count as named."""
    roh = {
        "title": "Couscous",
        "ingredients": [{"name": "Couscous", "amount": 100, "unit": "g"}],
        "instructions": ["Mischen"],
        **felder,
    }
    return Recipe.model_validate_json(json.dumps(roh))


async def _aendern_per_put(monkeypatch, basis, antwort):
    recipes._stand("telefon").saved = ("abc", basis)
    falscher_generator(monkeypatch, antwort)
    gesehen = []

    def handler(request: httpx.Request) -> httpx.Response:
        gesehen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=api_antwort(basis))
        return httpx.Response(200, json={"id": "abc"})

    ergebnis = await handle_modify_recipe({"change": "x"}, transport=httpx.MockTransport(handler))
    assert ergebnis["ok"] is True
    return ergebnis, json.loads(gesehen[1].content), recipes._stand("telefon").saved[1]


_LEERBAR = [
    ("description", "description", "Sommerlich"),
    ("prep_time_minutes", "prepTime", 10),
    ("cook_time_minutes", "cookTime", 0),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("feld, schluessel, alt", _LEERBAR)
async def test_put_sends_null_for_a_removed_field(monkeypatch, feld, schluessel, alt):
    _, body, gemerkt = await _aendern_per_put(
        monkeypatch, _voll(), _antwort_des_modells(**{feld: None})
    )
    assert body[schluessel] is None
    assert getattr(gemerkt, feld) is None


@pytest.mark.asyncio
async def test_put_leaves_out_omitted_fields_and_keeps_their_values(monkeypatch):
    ergebnis, body, gemerkt = await _aendern_per_put(monkeypatch, _voll(), _antwort_des_modells())
    assert set(body) == {"title"}
    assert gemerkt.model_dump() == _voll().model_dump()
    assert ergebnis["portionen"] == 6


@pytest.mark.asyncio
async def test_put_sends_changed_fields(monkeypatch):
    neu = dict(
        description="Winterlich",
        servings=2,
        prep_time_minutes=5,
        cook_time_minutes=20,
        tags=["warm"],
    )
    _, body, gemerkt = await _aendern_per_put(monkeypatch, _voll(), _antwort_des_modells(**neu))
    assert (body["description"], body["servings"], body["tags"]) == ("Winterlich", 2, ["warm"])
    assert (body["prepTime"], body["cookTime"]) == (5, 20)
    assert gemerkt.servings == 2 and gemerkt.tags == ["warm"]


@pytest.mark.asyncio
async def test_put_sends_explicitly_empty_tags(monkeypatch):
    _, body, gemerkt = await _aendern_per_put(monkeypatch, _voll(), _antwort_des_modells(tags=[]))
    assert body["tags"] == [] and gemerkt.tags == []


@pytest.mark.asyncio
async def test_put_sends_no_null_for_a_field_that_was_already_empty(monkeypatch):
    leer = dict(description=None, prep_time_minutes=None, cook_time_minutes=None)
    _, body, _ = await _aendern_per_put(monkeypatch, _voll(**leer), _antwort_des_modells(**leer))
    assert not {"description", "prepTime", "cookTime"} & set(body)


@pytest.mark.asyncio
async def test_second_change_after_an_omission_still_knows_the_old_values(monkeypatch):
    await _aendern_per_put(monkeypatch, _voll(), _antwort_des_modells())
    zweite = _antwort_des_modells(description=None)
    basis = recipes._stand("telefon").saved[1]
    _, body, _ = await _aendern_per_put(monkeypatch, basis, zweite)
    assert body["description"] is None and "servings" not in body


@pytest.mark.asyncio
async def test_unsaved_draft_keeps_omitted_fields_and_posts_without_null(monkeypatch):
    recipes._stand("telefon").draft = _voll()
    falscher_generator(monkeypatch, _antwort_des_modells(description=None))
    ergebnis = await handle_modify_recipe({"change": "ohne Beschreibung"})
    entwurf = recipes._stand("telefon").draft
    assert entwurf.description is None
    assert (entwurf.servings, entwurf.tags, entwurf.prep_time_minutes) == (6, ["schnell"], 10)
    assert ergebnis["portionen"] == 6

    transport, gesehen = _antwort(201, {"id": "abc"})
    await handle_confirm_recipe({}, transport=transport)
    body = json.loads(gesehen[0].content)
    assert gesehen[0].method == "POST"
    assert "description" not in body and None not in body.values()
    assert (body["servings"], body["tags"], body["prepTime"]) == (6, ["schnell"], 10)


def test_output_schema_leaves_these_fields_optional():
    """If they ever become required, the model_fields_set handling is moot."""
    from anthropic import transform_schema

    schema = transform_schema(Recipe)
    assert set(schema["required"]) == {"title", "ingredients", "instructions"}


def test_change_prompt_asks_for_explicit_null():
    assert "ausdrücklich auf null" in recipes._aenderungs_prompt(_voll(), "x")


def test_output_schema_names_the_categories():
    from anthropic import transform_schema

    feld = transform_schema(Recipe)["$defs"]["Ingredient"]["properties"]["category"]
    assert feld["enum"] == list(recipes.CATEGORIES)
    assert len(feld["enum"]) == 11 and feld["enum"][-1] == "Sonstiges"


@pytest.mark.parametrize("wert", ["Gemüse", "", None, 3, ["Tiefkühl"]])
def test_unknown_category_becomes_sonstiges(wert):
    rezept = _antwort_des_modells(ingredients=[{"name": "Möhre", "category": wert}])
    assert rezept.ingredients[0].category == "Sonstiges"


def test_known_category_arrives_in_the_payload():
    rezept = _antwort_des_modells(ingredients=[{"name": "Möhre", "category": "Obst & Gemüse"}])
    assert recipes._payload(rezept)["ingredients"][0]["category"] == "Obst & Gemüse"


# --- modify_recipe starts from the state in the app (#134) ------------------


def _in_der_app_geaendert(**felder):
    """The saved recipe after somebody improved it in the app."""
    basis = baue_rezept()
    antwort = api_antwort(
        basis,
        title="Omas Couscous",
        description="Mit Zitrone, so mögen es die Kinder.",
        servings=6,
        prepTime=20,
        rating=5,
        imageUrl="https://example.test/bild.jpg",
        source="manual",
    )
    antwort["ingredients"][1]["ingredient"] = {
        "id": "i9",
        "name": "Aubergine",
        "category": "Obst & Gemüse",
    }
    antwort["ingredients"][1].update(amount="0.5", unit="kg")
    antwort.update(felder)
    return antwort


def _app(get_status=200, get_body=None, put_status=200):
    anfragen = []

    def handler(request: httpx.Request) -> httpx.Response:
        anfragen.append(request)
        if request.method == "GET":
            if isinstance(get_body, str):
                return httpx.Response(get_status, text=get_body)
            return httpx.Response(get_status, json=get_body or _in_der_app_geaendert())
        return httpx.Response(put_status, json={"id": "abc-123"})

    return anfragen, httpx.MockTransport(handler)


def _gespeichert(monkeypatch, antwort_der_ki=None):
    """A recipe saved by phone; the model echoes what it was given unless told otherwise."""
    recipes._stand("telefon").saved = ("abc-123", baue_rezept())
    prompts = []

    async def fake(query: str) -> Recipe:
        prompts.append(query)
        if antwort_der_ki:
            return antwort_der_ki
        roh = query.split("als JSON:\n\n", 1)[1].split("\n\nÄndere es so:", 1)[0]
        return Recipe.model_validate_json(roh)

    monkeypatch.setattr(recipes, "_generate_recipe", fake)
    return prompts


async def _aendern(transport, change="mit Minze"):
    return await handle_modify_recipe({"change": change}, transport=transport)


def _modell(monkeypatch, **aenderung):
    """A model that returns what it was given, with the given fields replaced."""
    recipes._stand("telefon").saved = ("abc-123", baue_rezept())
    prompts = []

    async def fake(query: str) -> Recipe:
        prompts.append(query)
        roh = json.loads(query.split("als JSON:\n\n", 1)[1].split("\n\nÄndere es so:", 1)[0])
        for feld, wert in aenderung.items():
            roh[feld] = wert(roh[feld]) if callable(wert) else wert
        return Recipe.model_validate(roh)

    monkeypatch.setattr(recipes, "_generate_recipe", fake)
    return prompts


def _mehr_minze(zutaten):
    return [*zutaten, {"name": "Minze", "amount": 1, "unit": "bund"}]


def _noch_ein_schritt(schritte):
    return [*schritte, "Mit Minze bestreuen"]


@pytest.mark.asyncio
async def test_changes_made_in_the_app_survive_a_change_by_phone(monkeypatch):
    prompts = _modell(monkeypatch, ingredients=_mehr_minze)
    anfragen, transport = _app()

    ergebnis = await _aendern(transport)

    assert ergebnis["ok"] is True
    assert [r.method for r in anfragen] == ["GET", "PUT"]
    assert anfragen[0].url.path == "/api/agent/recipes/abc-123"
    assert anfragen[0].headers["authorization"] == "Bearer geheim"
    assert "Omas Couscous" in prompts[0] and "Aubergine" in prompts[0]
    body = json.loads(anfragen[1].content)
    assert body["title"] == "Omas Couscous"
    assert body["description"] == "Mit Zitrone, so mögen es die Kinder."
    assert body["servings"] == 6 and body["prepTime"] == 20
    assert body["tags"] == ["schnell"]
    assert body["ingredients"] == [
        {"name": "Couscous", "amount": 100.0, "unit": "g", "category": "Sonstiges"},
        {"name": "Aubergine", "amount": 0.5, "unit": "kg", "category": "Obst & Gemüse"},
        {"name": "Minze", "amount": 1.0, "unit": "bund", "category": "Sonstiges"},
    ]
    # Omitted fields stay as they are on the server.
    omitted = {"instructions", "source", "language", "imageUrl", "rating", "components"}
    assert not omitted & set(body)


@pytest.mark.asyncio
async def test_unchanged_ingredients_and_steps_are_not_sent(monkeypatch):
    _modell(monkeypatch, title="Couscous für alle", servings=8)
    # Stored with spaces around a name: the server trims before comparing.
    app = _in_der_app_geaendert()
    app["ingredients"][0]["ingredient"]["name"] = " Couscous "
    anfragen, transport = _app(get_body=app)

    assert (await _aendern(transport))["ok"] is True

    body = json.loads(anfragen[1].content)
    assert body["title"] == "Couscous für alle" and body["servings"] == 8
    assert "ingredients" not in body and "instructions" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "aenderung, gesendet",
    [
        (lambda z: [{**z[0], "amount": 200}, z[1]], "ingredients"),
        (lambda z: [{**z[0], "unit": "kg"}, z[1]], "ingredients"),
        (lambda z: z[::-1], "ingredients"),
    ],
)
async def test_changed_amount_unit_or_order_is_sent(monkeypatch, aenderung, gesendet):
    _modell(monkeypatch, ingredients=aenderung)
    anfragen, transport = _app()

    await _aendern(transport)

    body = json.loads(anfragen[1].content)
    assert gesendet in body and "instructions" not in body


@pytest.mark.asyncio
async def test_description_added_in_the_app_can_be_deleted_by_phone(monkeypatch):
    basis = baue_rezept()
    neu = Recipe(
        title="Omas Couscous",
        description=None,
        ingredients=basis.ingredients,
        instructions=basis.instructions,
    )
    _gespeichert(monkeypatch, neu)
    anfragen, transport = _app()

    await _aendern(transport, "lösch die Beschreibung")

    body = json.loads(anfragen[1].content)
    assert body["description"] is None
    assert "tags" not in body and "prepTime" not in body and "servings" not in body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status, body",
    [
        (500, {"error": "x"}),
        (502, "<html>Bad gateway</html>"),
        (401, {"error": "Unauthorized"}),
        (200, "not json"),
        (200, {"id": "abc-123"}),
        (200, _in_der_app_geaendert(ingredients=[{"amount": "1", "unit": "g"}])),
        (200, _in_der_app_geaendert(tags=None)),
    ],
)
async def test_failed_read_changes_nothing(monkeypatch, status, body):
    prompts = _gespeichert(monkeypatch)
    vorher = recipes._stand("telefon").saved
    anfragen, transport = _app(status, body)

    ergebnis = await _aendern(transport)

    assert ergebnis["ok"] is False
    assert "nichts geändert" in ergebnis["ack"]
    assert [r.method for r in anfragen] == ["GET"] and prompts == []
    assert recipes._stand("telefon").saved is vorher
    assert recipes._stand("telefon").draft is None


@pytest.mark.asyncio
async def test_network_error_while_reading_changes_nothing(monkeypatch):
    prompts = _gespeichert(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        raise httpx.ReadTimeout("zu langsam")

    ergebnis = await _aendern(httpx.MockTransport(handler))

    assert ergebnis["ok"] is False and "nichts geändert" in ergebnis["ack"]
    assert prompts == [] and recipes._stand("telefon").saved is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("get_status, put_status", [(404, 200), (200, 404)])
async def test_recipe_deleted_in_the_app_is_not_created_again(monkeypatch, get_status, put_status):
    _gespeichert(monkeypatch)
    anfragen, transport = _app(get_status, put_status=put_status)

    ergebnis = await _aendern(transport)

    assert ergebnis["ok"] is False and "nicht mehr" in ergebnis["ack"]
    assert "speichern" not in ergebnis["ack"]
    assert "POST" not in [r.method for r in anfragen]
    assert recipes._stand("telefon").saved is None
    assert recipes._stand("telefon").draft is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "felder",
    [
        {"title": "x" * 201},
        {"instructions": []},
        {"description": "x" * (recipes.MAX_DESCRIPTION_LENGTH + 1)},
        {"instructions": ["x" * (recipes.MAX_STEP_LENGTH + 1)]},
        {"instructions": ["Rühren"] * (recipes.MAX_STEPS + 1)},
        {"tags": [{"tag": {"name": "x" * (recipes.MAX_TAG_LENGTH + 1)}}]},
        {
            "ingredients": [
                {
                    "amount": "1",
                    "unit": "g",
                    "ingredient": {
                        "name": "x" * (recipes.MAX_INGREDIENT_NAME_LENGTH + 1),
                        "category": "Sonstiges",
                    },
                }
            ]
        },
    ],
)
async def test_recipe_that_would_lose_something_is_left_to_the_app(monkeypatch, felder):
    prompts = _gespeichert(monkeypatch)
    anfragen, transport = _app(get_body=_in_der_app_geaendert(**felder))

    ergebnis = await _aendern(transport)

    assert ergebnis == {"ok": False, "ack": "Dieses Rezept kann ich nur in der App ändern."}
    assert [r.method for r in anfragen] == ["GET"] and prompts == []


def _reiter(schritte=("Quellen lassen",), zutaten=("Couscous",)):
    return {
        "name": "Reiter",
        "ingredients": [{"name": n, "amount": 1, "unit": "g"} for n in zutaten],
        "instructions": list(schritte),
    }


# Every ingredient and step of these tabs is also in the flat lists.
_GEDECKT = [
    _reiter((" Quellen lassen ", "Anbraten"), ("couscous ",)),
    _reiter(("Mischen",), ("AUBERGINE",)),
]
# A menu import: `instructions` holds the first course only.
_MENUE = [_reiter(), _reiter(("Sahne schlagen",), ("Aubergine",))]
_ZUTAT_FEHLT = [_reiter(), _reiter(("Mischen",), ("Sahne",))]


@pytest.mark.asyncio
@pytest.mark.parametrize("komponenten", [[], _GEDECKT])
@pytest.mark.parametrize(
    "aenderung", [{"ingredients": _mehr_minze}, {"instructions": _noch_ein_schritt}]
)
async def test_recipe_with_tabs_is_changed_like_any_other(monkeypatch, komponenten, aenderung):
    _modell(monkeypatch, **aenderung)
    anfragen, transport = _app(get_body=_in_der_app_geaendert(components=komponenten))

    assert (await _aendern(transport))["ok"] is True

    assert [r.method for r in anfragen] == ["GET", "PUT"]
    assert "components" not in json.loads(anfragen[1].content)


@pytest.mark.asyncio
@pytest.mark.parametrize("komponenten", [_MENUE, _ZUTAT_FEHLT])
@pytest.mark.parametrize(
    "aenderung", [{"ingredients": _mehr_minze}, {"instructions": _noch_ein_schritt}]
)
async def test_menu_recipe_keeps_its_ingredients_and_steps(monkeypatch, komponenten, aenderung):
    _modell(monkeypatch, **aenderung)
    vorher = recipes._stand("telefon").saved
    anfragen, transport = _app(get_body=_in_der_app_geaendert(components=komponenten))

    ergebnis = await _aendern(transport)

    assert ergebnis == {
        "ok": False,
        "ack": "Dieses Rezept besteht aus mehreren Gängen, das kann ich nicht ändern.",
    }
    assert [r.method for r in anfragen] == ["GET"]
    assert recipes._stand("telefon").saved is vorher


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "aenderung",
    [
        {"title": "Menü am Sonntag"},
        {"description": None},
        {"prep_time_minutes": 45, "cook_time_minutes": 90},
        {"servings": 2},
    ],
)
async def test_menu_recipe_allows_changes_outside_ingredients_and_steps(monkeypatch, aenderung):
    _modell(monkeypatch, **aenderung)
    anfragen, transport = _app(get_body=_in_der_app_geaendert(components=_MENUE))

    assert (await _aendern(transport))["ok"] is True

    body = json.loads(anfragen[1].content)
    assert not {"ingredients", "instructions", "components"} & set(body)


# --- read_recipe: ingredients per tab, amount 0 (#135) ----------------------


def _mit_reitern():
    return _rezept_mit(
        servings=4,
        instructions=["flach"],
        ingredients=[
            _zutat("300", name="Mehl"),
            _zutat("150", name="Butter"),
            _zutat("0", "prise", "Salz"),
        ],
        components=[
            {
                "name": "Teig",
                "instructions": ["Kneten"],
                "ingredients": [
                    {"name": "Mehl", "amount": 300, "unit": "g"},
                    {"name": "Butter", "amount": 100, "unit": "g"},
                    {"name": "Salz", "amount": 0, "unit": "prise"},
                ],
            },
            {
                "name": "Streusel",
                "instructions": ["Krümeln"],
                "ingredients": [
                    {"name": "Butter", "amount": 50, "unit": "g"},
                    {"name": "Zucker", "amount": 2, "unit": "EL"},
                    {"name": "Zimt"},
                    "kaputt",
                ],
            },
        ],
    )


@pytest.mark.asyncio
async def test_read_recipe_gives_ingredients_per_tab_and_drops_zero():
    e = await _lesen(_mit_reitern())

    assert e["zutaten"] == ["300 Gramm Mehl", "150 Gramm Butter", "Salz"]
    assert [r["zutaten"] for r in e["reiter"]] == [
        ["300 Gramm Mehl", "100 Gramm Butter", "Salz"],
        ["50 Gramm Butter", "2 Esslöffel Zucker", "Zimt"],
    ]


@pytest.mark.asyncio
async def test_read_recipe_scales_tab_ingredients_like_the_flat_list():
    transport, _ = _antwort(200, _mit_reitern())

    e = await recipes.handle_read_recipe({"recipe_id": "abc", "portionen": 6}, transport=transport)

    assert e["zutaten"] == ["450 Gramm Mehl", "225 Gramm Butter", "Salz"]
    assert [r["zutaten"] for r in e["reiter"]] == [
        ["450 Gramm Mehl", "150 Gramm Butter", "Salz"],
        ["75 Gramm Butter", "3 Esslöffel Zucker", "Zimt"],
    ]


def test_read_recipe_description_names_tab_ingredients():
    beschreibung = next(s for s in ALL_TOOL_SCHEMAS if s["name"] == "read_recipe")["description"]
    assert "Jeder Reiter hat auch eigene 'zutaten'" in beschreibung


def test_change_prompt_asks_to_keep_untouched_ingredients_and_steps_verbatim():
    prompt = recipes._aenderungs_prompt(_voll(), "nenn es anders")
    assert "wortgleich und in derselben Reihenfolge" in prompt
    assert "mehr als 10 Schritte" in prompt


@pytest.mark.asyncio
async def test_removing_one_of_two_equal_ingredients_is_a_change(monkeypatch):
    zutat = {"amount": "1", "unit": "g", "ingredient": {"name": "Salz", "category": "Sonstiges"}}
    _modell(monkeypatch, ingredients=lambda z: z[:1])
    anfragen, transport = _app(get_body=_in_der_app_geaendert(ingredients=[zutat, zutat]))

    await _aendern(transport)

    assert [r.method for r in anfragen] == ["GET", "PUT"]
    assert len(json.loads(anfragen[1].content)["ingredients"]) == 1
