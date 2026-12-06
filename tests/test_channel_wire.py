"""Channel subscribe, unsubscribe, mute and unmute over the wire: gated, and the member is always the session member."""

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import bed.api.message as m


class _Svc:
    """A MessageService stand-in: the access gate and connection are supplied; the real channel body runs."""

    def __init__(self, state=None, err=None):
        self._state = state
        self._err = err

    def _check_access(self, websocket, op, message):
        return self._state, self._err

    @contextmanager
    def _message_conn(self):
        yield object()

    _channel_request = m.MessageService._channel_request


def _run(handler, svc, message):
    return asyncio.run(handler(svc, None, message))


def test_the_channel_ops_are_routed():
    assert m._TYPE_TO_OP["channel_subscribe"] == "channel_subscribe"
    assert m._OP_TO_HANDLER["channel_subscribe"] is m.MessageService._handle_channel_subscribe
    assert m._OP_TO_HANDLER["channel_mute"] is m.MessageService._handle_channel_mute


def test_a_denied_gate_changes_nothing():
    svc = _Svc(state=None, err={"code": "forbidden", "message": "no", "recoverable": False})
    with patch("bbsengine6.services.channel.subscriptions") as subs:
        out = _run(m.MessageService._handle_channel_subscribe, svc, {"channel": "empyre:global"})
    assert out["ok"] is False and out["code"] == "forbidden"
    subs.subscribe.assert_not_called()


def test_the_member_is_the_session_member_not_a_wire_name():
    svc = _Svc(state=SimpleNamespace(moniker="ada"))
    with patch("bbsengine6.services.channel.subscriptions") as subs:
        subs.subscribe.return_value = {"ok": True, "changed": True}
        _run(m.MessageService._handle_channel_subscribe, svc, {"channel": "empyre:global", "moniker": "bob"})
    assert subs.subscribe.call_args.args[0] == "ada"
    assert subs.subscribe.call_args.kwargs["acting"] == "ada"


def test_a_missing_channel_is_refused():
    svc = _Svc(state=SimpleNamespace(moniker="ada"))
    out = _run(m.MessageService._handle_channel_mute, svc, {})
    assert out["code"] == "missing_channel"
