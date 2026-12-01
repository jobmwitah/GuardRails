"""Tests for the installer's dotenv editor."""

import tempfile
import unittest
from pathlib import Path

from tools import envfile


class EnvFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / ".env"

    def tearDown(self):
        self._tmp.cleanup()

    def test_set_get_round_trip_preserves_special_characters(self):
        value = 'token with "quotes" #hash $dollar \\slash'
        envfile.set_value(self.path, "BRIDGE_TOKEN", value)
        self.assertEqual(envfile.values(self.path)["BRIDGE_TOKEN"], value)

    def test_set_replaces_existing_key_and_keeps_comments(self):
        self.path.write_text(
            "# keep me\nBRIDGE_TOKEN=old\nDISCORD_TOKEN=bot\n", encoding="utf-8"
        )
        envfile.set_value(self.path, "BRIDGE_TOKEN", "new")
        text = self.path.read_text(encoding="utf-8")
        self.assertIn("# keep me", text)
        self.assertIn("DISCORD_TOKEN=bot", text)
        self.assertEqual(text.count("BRIDGE_TOKEN="), 1)
        self.assertEqual(envfile.values(self.path)["BRIDGE_TOKEN"], "new")

    def test_empty_value_is_readable(self):
        envfile.set_value(self.path, "EMPTY", "")
        self.assertEqual(envfile.values(self.path)["EMPTY"], "")

    def test_delete_removes_key_only(self):
        self.path.write_text("A=1\nB=2\n", encoding="utf-8")
        envfile.delete_value(self.path, "A")
        values = envfile.values(self.path)
        self.assertNotIn("A", values)
        self.assertEqual(values["B"], "2")


if __name__ == "__main__":
    unittest.main()
