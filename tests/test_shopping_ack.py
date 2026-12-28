"""The add_shopping_item ack must not claim sprigs that are not on the list (#140)."""

import httpx
import pytest

from kitelefon import tools


async def _ack(monkeypatch, asked: dict, answer) -> str:
    transport = httpx.MockTransport(lambda request: httpx.Response(201, json=answer))
    client = httpx.AsyncClient
    monkeypatch.setattr(
        tools.httpx, "AsyncClient", lambda **kwargs: client(transport=transport, **kwargs)
    )
    result = await tools.handle_add_shopping_item(asked, "https://example.invalid", "secret")
    assert result["ok"] is True
    return result["ack"]


def _line(amount="1", unit="bund", name="Thymian"):
    return {"name": name, "amount": amount, "unit": unit, "listName": "Woche"}


THYME = {"name": "Thymian", "amount": 4, "unit": "zweig"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "asked, answer, expected",
    [
        # Converted by the server.
        (THYME, _line(), "Thymian steht jetzt auf der Einkaufsliste 'Woche' (dort 1 Bund)."),
        # A Bund was already listed, nothing was added: the answer is that line.
        (
            {"name": "thymian", "amount": 1, "unit": "stiel"},
            _line(amount="2.0"),
            "Thymian steht jetzt auf der Einkaufsliste 'Woche' (dort 2 Bund).",
        ),
        (
            THYME,
            _line(amount="1.5"),
            "Thymian steht jetzt auf der Einkaufsliste 'Woche' (dort 1.5 Bund).",
        ),
    ],
)
async def test_converted_sprigs_name_what_is_on_the_list(monkeypatch, asked, answer, expected):
    assert await _ack(monkeypatch, asked, answer) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        {"name": "Thymian", "unit": "bund", "listName": "Woche"},
        {"name": "Thymian", "amount": "1", "listName": "Woche"},
        _line(amount=None),
        _line(amount="viel"),
        _line(amount="nan"),
        _line(amount="0"),
        _line(unit=""),
        _line(unit=7),
        {"listName": "Woche"},
    ],
)
async def test_unreadable_answer_gives_ack_without_amount(monkeypatch, answer):
    ack = await _ack(monkeypatch, THYME, answer)
    assert ack == "Thymian steht jetzt auf der Einkaufsliste 'Woche'."


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "amount, unit, spoken",
    [(4, "zweig", "4 Zweige"), (1, "stiel", "1 Stiel"), (1.5, "zweig", "1.5 Zweige")],
)
async def test_unchanged_sprig_unit_is_readable(monkeypatch, amount, unit, spoken):
    asked = {"name": "Thymian", "amount": amount, "unit": unit}
    ack = await _ack(monkeypatch, asked, _line(amount=str(amount), unit=unit))
    assert ack == f"Thymian ({spoken}) auf die Einkaufsliste 'Woche' gesetzt."


@pytest.mark.asyncio
async def test_other_units_keep_their_ack(monkeypatch):
    asked = {"name": "Mehl", "amount": 500, "unit": "g"}
    ack = await _ack(monkeypatch, asked, _line(amount="1", unit="kg", name="Weizenmehl"))
    assert ack == "Mehl (500.0 g) auf die Einkaufsliste 'Woche' gesetzt."
