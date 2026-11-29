"""A front end finds its stored session token without knowing the moniker up front.

The token file name includes the moniker, so a fresh run cannot name it before the prompt. authenticate_status now
writes a small session pointer (the moniker) beside the token, keyed to the terminal. stored_session_token() reads that
pointer and returns the stored (moniker, token), or None when there is no usable pointer or token.
"""

import os
import tempfile
import unittest
from unittest.mock import patch

from bed.tools import authenticate as auth_mod


class TestStoredSessionToken(unittest.TestCase):
    def test_no_pointer_means_no_stored_session(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(auth_mod.stored_session_token(directory=d, fd=0))

    def test_a_successful_login_is_found_again_by_the_same_terminal(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "secret")), \
             patch.object(auth_mod, "_login", return_value=("ok", "tok-1", "jam")):
            auth_mod.authenticate_status(directory=d, title="t", fd=0)
            self.assertEqual(auth_mod.stored_session_token(directory=d, fd=0), ("jam", "tok-1"))

    def test_the_pointer_is_keyed_to_the_terminal(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "secret")), \
             patch.object(auth_mod, "_login", return_value=("ok", "tok-1", "jam")):
            auth_mod.authenticate_status(directory=d, title="t", fd=0)
            with patch.object(auth_mod.token_name, "_tty_name", return_value="pts_9"):
                self.assertIsNone(auth_mod.stored_session_token(directory=d, fd=0))

    def test_a_pointer_whose_token_file_is_gone_is_not_a_session(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "secret")), \
             patch.object(auth_mod, "_login", return_value=("ok", "tok-1", "jam")):
            auth_mod.authenticate_status(directory=d, title="t", fd=0)
            for name in os.listdir(d):
                if name.endswith(".token") and not name.startswith("session-"):
                    os.unlink(os.path.join(d, name))
            self.assertIsNone(auth_mod.stored_session_token(directory=d, fd=0))

    def test_a_refused_login_stores_no_pointer(self):
        with tempfile.TemporaryDirectory() as d, \
             patch.object(auth_mod, "_presentation", return_value=lambda **k: ("jam", "wrong")), \
             patch.object(auth_mod, "_login", return_value=("bad_credentials", "", "jam")):
            auth_mod.authenticate_status(directory=d, title="t", fd=0)
            self.assertIsNone(auth_mod.stored_session_token(directory=d, fd=0))
