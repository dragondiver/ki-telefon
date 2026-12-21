"""Eine Ausnahme im Werkzeug-Handler beendet den Anruf nicht (#93)."""

import json
import logging

from test_realtime import FakeTransport

from kitelefon.realtime import RealtimeSession, SessionState
from kitelefon.roles import ROLES


def _session(t, handler):
    s = RealtimeSession(
        transport=t,
        role=ROLES[0],
        on_audio=lambda b: None,
        tool_handler=handler,
    )
    s._transition(SessionState.LISTENING)
    return s


def _ereignis(name, args='{"x": 1}'):
    return {
        "type": "response.function_call_arguments.done",
        "name": name,
        "call_id": "c1",
        "arguments": args,
    }


def _typen(t, typ):
    return [m for m in t.sent if m.get("type") == typ]


async def test_ausnahme_im_handler_wird_ergebnis_und_anruf_laeuft_weiter(caplog):
    def kaputt(name, args):
        raise ValueError("Rezept abgeschnitten")

    t = FakeTransport()
    s = _session(t, kaputt)
    with caplog.at_level(logging.ERROR, logger="kitelefon.realtime"):
        await s._handle_server_event(_ereignis("suggest_recipe"))

    ausgabe = _typen(t, "conversation.item.create")
    assert len(ausgabe) == 1
    ergebnis = json.loads(ausgabe[0]["item"]["output"])
    assert ergebnis["ok"] is False
    assert "ValueError" in ergebnis["error"]
    assert len(_typen(t, "response.create")) == 1
    assert s._state is not SessionState.ERROR
    assert any(r.exc_info for r in caplog.records)


async def test_async_handler_ausnahme_wird_ebenso_gefangen():
    async def kaputt(name, args):
        raise RuntimeError("boom")

    t = FakeTransport()
    s = _session(t, kaputt)
    await s._handle_server_event(_ereignis("suggest_recipe"))
    ergebnis = json.loads(_typen(t, "conversation.item.create")[0]["item"]["output"])
    assert ergebnis["ok"] is False
    assert len(_typen(t, "response.create")) == 1


async def test_nur_name_werkzeug_loggt_weder_argumente_noch_ausnahmetext(caplog):
    def kaputt(name, args):
        raise ValueError("geheimer Mailtext")

    t = FakeTransport()
    s = _session(t, kaputt)
    with caplog.at_level(logging.DEBUG, logger="kitelefon.realtime"):
        await s._handle_server_event(
            _ereignis("per_mail_schicken", '{"text": "geheimer Mailtext"}')
        )

    assert "geheimer Mailtext" not in caplog.text
    assert "ValueError" in caplog.text
    ausgabe = _typen(t, "conversation.item.create")[0]["item"]["output"]
    assert "geheimer Mailtext" not in ausgabe
    assert json.loads(ausgabe)["ok"] is False
