"""authenticate_status: the login status is returned, not lost. authenticate keeps its (moniker, token) shape.

A refused login must say why (the bed status code), so a front end can tell a bad password from an unreachable
daemon. BedUnavailable from the wire call propagates unchanged.
"""

import os
import tempfile
import unittest
from unittest.mock import patch

from bed.client.exceptions import BedUnavailable
from bed.tools import authenticate as auth_mod


class TestAuthenticateStatus(unittest.TestCase):
    def test_a_good_login_returns_ok_the_token_and_the_moniker(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "secret")), \
             patch.object(auth_mod, "_login", return_value=("ok", "tok-1", "jam")):
            status, token, moniker = auth_mod.authenticate_status(directory=d, title="t", fd=0)
        self.assertEqual((status, token, moniker), ("ok", "tok-1", "jam"))

    def test_a_refused_login_returns_the_bed_status_code(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "wrong")), \
             patch.object(auth_mod, "_login", return_value=("bad_credentials", "", "jam")):
            status, token, moniker = auth_mod.authenticate_status(directory=d, title="t", fd=0)
            self.assertEqual(status, "bad_credentials")
            self.assertEqual(token, "")
            self.assertEqual(os.listdir(d), [])

    def test_a_refusal_is_not_hidden_behind_a_generic_code(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "x")), \
             patch.object(auth_mod, "_login", return_value=("database_error", "", "jam")):
            status, _, _ = auth_mod.authenticate_status(directory=d, title="t", fd=0)
        self.assertEqual(status, "database_error")

    def test_bed_unavailable_propagates_unchanged(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "x")), \
             patch.object(auth_mod, "_login", side_effect=BedUnavailable("refused")):
            with self.assertRaises(BedUnavailable):
                auth_mod.authenticate_status(directory=d, title="t", fd=0)


class TestAuthenticateUnchanged(unittest.TestCase):
    def test_authenticate_still_returns_moniker_and_empty_token_on_refusal(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "wrong")), \
             patch.object(auth_mod, "_login", return_value=("bad_credentials", "", "jam")):
            self.assertEqual(auth_mod.authenticate(directory=d, title="t", fd=0), ("jam", ""))


if __name__ == "__main__":
    unittest.main()
