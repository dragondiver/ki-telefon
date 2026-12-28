"""Recipe haelt die Grenzen von createRecipeSchema in mise-en-place ein (#109)."""

import json
import logging

import httpx
from anthropic import transform_schema

from kitelefon.agents import recipes
from kitelefon.agents.recipes import Recipe


def _roh(**felder):
    return {
        "title": "Dal",
        "ingredients": [{"name": "Linsen"}],
        "instructions": ["Kochen."],
        **felder,
    }


def _js_laenge(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def test_zu_lange_antwort_wird_gekuerzt_statt_verworfen(caplog):
    with caplog.at_level(logging.WARNING, logger="kitelefon.agents.recipes"):
        rezept = Recipe.model_validate_json(
            json.dumps(
                _roh(
                    title="t" * 201,
                    description="d" * 2001,
                    instructions=["s" * 5001] + ["Schritt."] * 100,
                    tags=["g" * 51] + [f"tag{i}" for i in range(30)],
                    ingredients=[{"name": "n" * 301}] + [{"name": "Salz"}] * 100,
                )
            )
        )

    assert len(rezept.title) == 200
    assert len(rezept.description) == 2000
    assert len(rezept.instructions) == 100
    assert len(rezept.instructions[0]) == 5000
    assert len(rezept.tags) == 30
    assert len(rezept.tags[0]) == 50
    assert len(rezept.ingredients) == 100
    assert len(rezept.ingredients[0].name) == 300
    assert "gekürzt" in caplog.text


def test_gezaehlt_wird_wie_in_mise_en_place():
    # Ein Emoji zaehlt in JavaScript doppelt; kein halbes Paar am Ende.
    rezept = Recipe.model_validate(_roh(tags=["a" + "🍲" * 30]))
    assert _js_laenge(rezept.tags[0]) == 49
    rezept.tags[0].encode("utf-8")


def test_leere_schritte_und_tags_fallen_weg():
    rezept = Recipe.model_validate(_roh(instructions=["", "Kochen.", "  "], tags=["", "schnell"]))
    assert rezept.instructions == ["Kochen."]
    assert rezept.tags == ["schnell"]


def test_grenzen_stehen_im_ausgabeschema():
    schema = json.dumps(transform_schema(Recipe), ensure_ascii=False)
    assert "Höchstens 2000 Zeichen." in schema


async def test_gekuerztes_rezept_geht_so_an_mise_en_place(monkeypatch):
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_URL", "https://example.test")
    monkeypatch.setenv("KITELEFON_MISE_EN_PLACE_SECRET", "geheim")
    stand = recipes._stand("test-grenzen")
    stand.draft = Recipe.model_validate(_roh(description="d" * 3000, tags=[""]))
    gesendet = {}

    def handler(request):
        gesendet.update(json.loads(request.content))
        return httpx.Response(201, json={"id": "1"})

    await recipes.handle_confirm_recipe(
        {}, transport=httpx.MockTransport(handler), aufrufer="test-grenzen"
    )

    assert len(gesendet["description"]) == 2000
    assert gesendet["tags"] == []
