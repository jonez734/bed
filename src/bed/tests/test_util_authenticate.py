"""Shared Bed session auth: reuse valid tokens, prompt on rejection."""

from __future__ import annotations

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
