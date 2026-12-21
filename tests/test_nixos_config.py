"""Settings fixed by a NixOS configuration (services.treehouse.settings, docs/nixos.md section 5): copied into a
marked block at the end of sharedbox.conf, winning over earlier lines, refused by set_config."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import sbcommon as sb  # noqa: E402


class NixSettings(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.conf = os.path.join(self.d, "sharedbox.conf")
        self.nix = os.path.join(self.d, "settings.conf")
        with open(self.conf, "w") as f:
            f.write("# comment\nMAIL_TO=old@example.net\nWEB_PORT=8090\n")
        self._old = sb.NIX_SETTINGS
        sb.NIX_SETTINGS = self.nix

    def tearDown(self):
        sb.NIX_SETTINGS = self._old

    def write_nix(self, text):
        with open(self.nix, "w") as f:
            f.write(text)

    def test_block_wins_and_is_rewritten(self):
        self.write_nix("# from Nix\nMAIL_TO=ada@example.net\nSCHEDULED_REBOOT_DAYS=Sun\n")
        sb.write_nix_block(self.conf)
        cfg = sb.load_config(self.conf)
        self.assertEqual(cfg["MAIL_TO"], "ada@example.net")
        self.assertEqual(cfg["SCHEDULED_REBOOT_DAYS"], "Sun")
        self.assertEqual(cfg["WEB_PORT"], "8090")
        # idempotent: one block, at the end
        sb.write_nix_block(self.conf)
        text = open(self.conf).read()
        self.assertEqual(text.count(sb.NIX_BLOCK_START), 1)
        self.assertTrue(text.rstrip().endswith(sb.NIX_BLOCK_END))
        self.assertIn("MAIL_TO=old@example.net", text)   # the runtime value is kept underneath

    def test_removed_key_hands_back_the_runtime_value(self):
        self.write_nix("MAIL_TO=ada@example.net\n")
        sb.write_nix_block(self.conf)
        self.write_nix("")
        sb.write_nix_block(self.conf)
        self.assertEqual(sb.load_config(self.conf)["MAIL_TO"], "old@example.net")
        self.assertNotIn(sb.NIX_BLOCK_START, open(self.conf).read())

    def test_set_config_refuses_fixed_keys(self):
        self.write_nix("MAIL_TO=ada@example.net\n")
        with self.assertRaises(sb.LockedSetting):
            sb.set_config({"MAIL_TO": "bob@example.net"}, self.conf)
        with self.assertRaises(ValueError):   # callers that catch ValueError still do
            sb.set_config({"MAIL_TO": "bob@example.net", "WEB_PORT": "8091"}, self.conf)
        sb.set_config({"WEB_PORT": "8091"}, self.conf)
        self.assertEqual(sb.load_config(self.conf)["WEB_PORT"], "8091")

    def test_no_nixos_no_block(self):
        sb.write_nix_block(self.conf)
        self.assertNotIn(sb.NIX_BLOCK_START, open(self.conf).read())
        self.assertEqual(sb.nix_settings(), {})


if __name__ == "__main__":
    unittest.main()
