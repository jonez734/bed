"""Shared Bed session auth: reuse valid tokens, prompt on rejection."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

from bed.tools import authenticate as bed_authenticate
from bed.tools import store
from bed.util import authenticate


def test_valid_stored_token_reconnects_without_prompt():
    with patch.object(
        bed_authenticate, "stored_session_token", return_value=("jam", "old-token")
    ), patch(
        "bed.tools.token_name.token_file_path", return_value="/tokens/jam.token"
    ), patch(
        "bed.util._reconnect_stored_token",
        return_value={"ok": True, "token": "old-token", "moniker": "jam"},
    ), patch.object(bed_authenticate, "authenticate_status") as prompt:
        result = authenticate(directory="/tokens")

    assert result == ("ok", "old-token", "jam")
    prompt.assert_not_called()


def test_rejected_stored_token_falls_back_to_password_prompt():
    with patch.object(
        bed_authenticate, "stored_session_token", return_value=("jam", "stale-token")
    ), patch(
        "bed.tools.token_name.token_file_path", return_value="/tokens/jam.token"
    ), patch(
        "bed.util._reconnect_stored_token",
        return_value={"ok": False, "code": "token_invalid"},
    ), patch.object(
        bed_authenticate,
        "authenticate_status",
        return_value=("ok", "fresh-token", "jam"),
    ) as prompt:
        result = authenticate(directory="/tokens")

    assert result == ("ok", "fresh-token", "jam")
    assert prompt.call_args.kwargs["store_token"] is True


def test_bed_unavailable_does_not_prompt():
    with patch.object(
        bed_authenticate, "stored_session_token", return_value=("jam", "token")
    ), patch(
        "bed.tools.token_name.token_file_path", return_value="/tokens/jam.token"
    ), patch(
        "bed.util._reconnect_stored_token",
        return_value={"ok": False, "code": "bed_unavailable"},
    ), patch.object(bed_authenticate, "authenticate_status") as prompt:
        result = authenticate(directory="/tokens")

    assert result == ("bed_unavailable", "", "jam")
    prompt.assert_not_called()


def test_rotated_stored_token_is_written_back_securely():
    with patch.object(
        bed_authenticate, "stored_session_token", return_value=("jam", "old-token")
    ), patch(
        "bed.tools.token_name.token_file_path", return_value="/tokens/jam.token"
    ), patch(
        "bed.util._reconnect_stored_token",
        return_value={"ok": True, "token": "rotated-token", "moniker": "jam"},
    ), patch.object(store, "store_token") as write_token:
        result = authenticate(directory="/tokens")

    assert result == ("ok", "rotated-token", "jam")
    write_token.assert_called_once_with("/tokens/jam.token", "rotated-token")


def test_rejected_token_then_password_login_closes_each_loop_owned_connection():
    class LoopCheckingConnection:
        def __init__(self):
            self.loop_ids = []
            self.closed_loops = []

        async def __aenter__(self):
            self.loop_ids.append(asyncio.get_running_loop())
            return self

        async def __aexit__(self, _exc_type, _exc, _tb):
            self.closed_loops.append(asyncio.get_running_loop())

        async def send(self, message):
            loop = asyncio.get_running_loop()
            assert loop is self.loop_ids[-1]
            if message["type"] == "reconnect":
                return {"type": "error", "code": "token_invalid"}
            if message["type"] == "auth":
                return {
                    "type": "auth_result",
                    "token": "fresh-token",
                    "moniker": message["moniker"],
                }
            raise AssertionError(f"unexpected Bed message: {message!r}")

    args = bed_authenticate._default_bed_args()
    first_connection = LoopCheckingConnection()
    second_connection = LoopCheckingConnection()
    first_connection._args = args
    second_connection._args = args
    with patch.object(
        bed_authenticate, "stored_session_token", return_value=("jam", "stale-token")
    ), patch(
        "bed.tools.token_name.token_file_path", return_value="/tokens/jam.token"
    ), patch(
        "bed.client.singleton.BedConnection",
        side_effect=[first_connection, second_connection],
    ), patch.object(
        bed_authenticate, "_default_bed_args", return_value=args
    ), patch.object(
        bed_authenticate,
        "_presentation",
        return_value=lambda **_kwargs: ("", "bbs-password"),
    ), patch.object(store, "store_token"), patch.object(
        bed_authenticate, "_write_session_pointer"
    ):
        result = authenticate(directory="/tokens")

    assert result == ("ok", "fresh-token", "jam")
    assert len(first_connection.loop_ids) == len(first_connection.closed_loops) == 1
    assert len(second_connection.loop_ids) == len(second_connection.closed_loops) == 1
    assert first_connection.loop_ids[0] is first_connection.closed_loops[0]
    assert second_connection.loop_ids[0] is second_connection.closed_loops[0]
    assert first_connection.loop_ids[0] is not second_connection.loop_ids[0]
