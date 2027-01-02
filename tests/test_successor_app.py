"""Copy integrity and independent account scheduling."""
import io
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402
sys.path.insert(0, sbtestenv.LIB)
import sbsuccessorapp as app  # noqa: E402
import sbsuccessorgroup as group  # noqa: E402


class Application(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.stage = self.home / "work"
        self.stage.mkdir()

    def test_damaged_reused_block_fails_end_to_end_digest(self):
        (self.home / "payload").write_bytes(b"bad")
        stream = io.BytesIO(b"=" + app.hashlib.sha256(b"old").digest())
        with mock.patch.object(app, "_space"), self.assertRaisesRegex(ValueError, "checksum"):
            app.receive(stream, {"size": 3}, self.home, self.stage)

    def test_changed_stage_cannot_displace_live_work(self):
        path = self.stage / "payload"
        path.write_bytes(b"verified")
        extra = self.stage / "extra"
        extra.touch()
        doc = dict(payload=app.identity(path), extra=app.identity(extra))
        path.write_bytes(b"changed")
        self.assertFalse(app.unchanged(self.stage, doc))

    def test_failed_account_does_not_block_another_or_replace_last_good_time(self):
        cfg = {"SUCCESSOR_MODE": "active", "BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2"}
        view = {"ok": True, "members": ["oakbox"], "main": "birchbox", "managed": True, "epoch": 2}
        now = int(time.time())
        with mock.patch.multiple(group, STATE=self.home, REPORT=self.home / "report",
                                 manifest=lambda: {"id": "sample", "members": {"ada": {}, "bob": {}}}, account=mock.Mock(side_effect=[0, (now, 1000, 0)])), \
                mock.patch.object(group.site, "request", return_value=view), \
                mock.patch.object(group.socket, "gethostname", return_value="oakbox"), \
                mock.patch.object(group.sb, "load_config", return_value=cfg), \
                mock.patch.object(group.sbfed, "role", return_value="secondary"):
            group.refresh()
            self.assertEqual(group.ready(cfg, "birchbox", 2), {"bob": now})
            self.assertFalse(group.ready(cfg, "birchbox", 3))
