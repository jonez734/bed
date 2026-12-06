"""Client methods for channel subscribe, unsubscribe, mute and unmute send the matching wire type with only a channel name.

The member is never named by the client; the server takes it from the session.
"""

import asyncio

from bed.client.messageservice import BedMessageServiceClient


class _Recording(BedMessageServiceClient):
    def __init__(self):
        self.sent = []

    async def _send_authed(self, message):
        self.sent.append(message)
        return {"ok": True, "type": message["type"] + "_result", "changed": True}


def _call(method, channel="empyre:global"):
    c = _Recording()
    out = asyncio.run(getattr(c, method)(channel))
    return c.sent, out


def test_subscribe_sends_channel_subscribe_with_the_channel_only():
    sent, out = _call("subscribe_channel")
    assert sent == [{"type": "channel_subscribe", "channel": "empyre:global"}]
    assert out["ok"] is True


def test_unsubscribe_sends_channel_unsubscribe():
    sent, _ = _call("unsubscribe_channel")
    assert sent == [{"type": "channel_unsubscribe", "channel": "empyre:global"}]


def test_mute_sends_channel_mute():
    sent, _ = _call("mute_channel")
    assert sent == [{"type": "channel_mute", "channel": "empyre:global"}]


def test_unmute_sends_channel_unmute():
    sent, _ = _call("unmute_channel")
    assert sent == [{"type": "channel_unmute", "channel": "empyre:global"}]


def test_no_client_method_names_a_member():
    for method in ("subscribe_channel", "unsubscribe_channel", "mute_channel", "unmute_channel"):
        sent, _ = _call(method)
        assert "moniker" not in sent[0] and "sender" not in sent[0]
