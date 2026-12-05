"""The message_reply wire op: gated, replier is the session member, and the reply result is reported on the wire."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import bed.api.message as m


class _Svc:
    """Stands in for MessageService: the access gate and the connection are supplied by the test."""

    def __init__(self, state=None, err=None):
        self._state = state
        self._err = err

    def _check_access(self, websocket, op, message):
        return self._state, self._err

    @contextmanager
    def _message_conn(self):
        yield object()


def _run(svc, message):
    return asyncio.run(m.MessageService._handle_reply(svc, None, message))


def test_a_denied_gate_returns_its_error_and_stores_nothing():
    svc = _Svc(state=None, err={"code": "forbidden", "message": "no", "recoverable": False})
    with patch("bbsengine6.message.reply_to") as rt:
        out = _run(svc, {"message_id": 5, "text": "yes"})
    assert out["ok"] is False and out["code"] == "forbidden"
    rt.assert_not_called()


def test_the_replier_is_the_session_member_not_a_wire_name():
    svc = _Svc(state=SimpleNamespace(moniker="ada"))
    with patch("bbsengine6.message.reply_to", return_value={"ok": True, "message_id": 9, "choice": "yes", "body": "yes"}) as rt:
        _run(svc, {"message_id": 5, "text": "yes", "sender": "bob"})
    assert rt.call_args.args[2] == "ada"


def test_a_successful_reply_is_reported_with_its_choice():
    svc = _Svc(state=SimpleNamespace(moniker="ada"))
    with patch("bbsengine6.message.reply_to", return_value={"ok": True, "message_id": 9, "choice": "yes", "body": "yes"}):
        out = _run(svc, {"message_id": 5, "text": "yes"})
    assert out == {"type": "message_reply_result", "ok": True, "message_id": 9, "choice": "yes", "body": "yes"}


def test_free_text_reaches_the_handler_unmatched():
    svc = _Svc(state=SimpleNamespace(moniker="ada"))
    with patch("bbsengine6.message.reply_to", return_value={"ok": True, "message_id": 10, "choice": None, "body": "call 555"}) as rt:
        out = _run(svc, {"message_id": 5, "text": "  call 555  "})
    assert rt.call_args.args[3] == "  call 555  "
    assert out["choice"] is None


def test_a_missing_message_id_is_refused():
    svc = _Svc(state=SimpleNamespace(moniker="ada"))
    out = _run(svc, {"text": "yes"})
    assert out["code"] == "missing_message_id"


def test_a_refused_reply_reports_the_reason_code():
    svc = _Svc(state=SimpleNamespace(moniker="ada"))
    with patch("bbsengine6.message.reply_to", return_value={"ok": False, "code": "already_replied"}):
        out = _run(svc, {"message_id": 5, "text": "yes"})
    assert out["ok"] is False and out["code"] == "already_replied"


def test_the_op_is_routed_to_the_reply_handler():
    assert m._TYPE_TO_OP["message_reply"] == "reply"
    assert m._OP_TO_HANDLER["reply"] is m.MessageService._handle_reply
