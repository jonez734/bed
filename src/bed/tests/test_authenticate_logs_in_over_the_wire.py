"""authenticate checks the password with the running bed, over the wire, never with a database of its own.

A front end (the TUI, the round viewer, a script) has no database configuration; the password check belongs to the daemon.
The shared sign-in must log in through BedAuthServiceClient, the same call bed auth login makes.
"""

import unittest
from unittest.mock import patch

from bed.tools import authenticate as auth_mod


class TestLoginOverTheWire(unittest.TestCase):
    def test_login_calls_the_running_bed_and_not_a_local_credential_store(self):
        reply = {"ok": True, "moniker": "alice", "token": "tok-1"}
        endpoint = object()
        with patch.object(auth_mod, "_default_bed_args", return_value=endpoint), patch(
            "bed.tools.auth.login_with_credentials", return_value=reply
        ) as login:
            status, token, moniker = auth_mod._login("alice", "pw")
        login.assert_called_once_with(endpoint, "alice", "pw")
        self.assertEqual((status, token, moniker), ("ok", "tok-1", "alice"))

    def test_a_refused_login_over_the_wire_returns_no_token(self):
        with patch(
            "bed.tools.auth.login_with_credentials",
            return_value={"ok": False, "code": "bad_credentials"},
        ):
            status, token, _ = auth_mod._login("alice", "wrong")
        self.assertEqual(token, "")
        self.assertNotEqual(status, "ok")


if __name__ == "__main__":
    unittest.main()
