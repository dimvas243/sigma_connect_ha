"""Offline regression tests for local login credentials."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import cloud_credentials as credentials


class CredentialsTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "credentials.json"

    def write(self, data):
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.path.chmod(0o600)

    def test_file_login(self):
        self.write({"email": " user@example.com ", "password": " p@ss % # "})
        with patch.object(credentials, "DEFAULT_FILE", self.path):
            self.assertEqual(credentials.read_credentials(), ("user@example.com", " p@ss % # "))

    def test_override(self):
        self.write({"email": "test@example.com", "password": "test"})
        self.assertEqual(credentials.read_credentials(self.path), ("test@example.com", "test"))

    def test_missing_default_prompts(self):
        with patch.object(credentials, "DEFAULT_FILE", self.path), \
                patch("builtins.input", return_value=" user@example.com "), \
                patch.object(credentials, "getpass", return_value="test"):
            self.assertEqual(credentials.read_credentials(), ("user@example.com", "test"))

    def test_missing_override_is_error(self):
        with self.assertRaises(credentials.CredentialError):
            credentials.read_credentials(self.path)

    def test_invalid_values_do_not_prompt(self):
        for data in ({}, {"email": "test", "password": ""}, [], {"email": 1, "password": "test"}):
            self.write(data)
            with self.assertRaises(credentials.CredentialError):
                credentials.read_credentials(self.path)

    def test_invalid_json_does_not_disclose_contents(self):
        self.path.write_text("invalid secret", encoding="utf-8")
        self.path.chmod(0o600)
        with self.assertRaises(credentials.CredentialError) as error:
            credentials.read_credentials(self.path)
        self.assertNotIn("secret", str(error.exception))

    @unittest.skipUnless(os.name == "posix", "POSIX permissions required")
    def test_public_file_rejected(self):
        self.write({"email": "test@example.com", "password": "test"})
        self.path.chmod(0o644)
        with self.assertRaisesRegex(credentials.CredentialError, "chmod 600"):
            credentials.read_credentials(self.path)


if __name__ == "__main__":
    unittest.main()
