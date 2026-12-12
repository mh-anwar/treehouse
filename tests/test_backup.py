"""Backups to a second drive (lib/sharedbox-backup): off without BACKUP_DIR, refuses the system drive, makes the
repository and its password once, never overwrites a password or another folder, keeps partial snapshots, prunes
once a day, takes over a hand-made restic setup, and the `box tune` check. A fake restic; no root, no disks.
    python3 -m unittest tests.test_backup -v"""

import importlib.machinery
import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


bk = load("sbbackup_test", os.path.join(LIB, "sharedbox-backup"))
tune = load("sbtune_backup", os.path.join(LIB, "sharedbox-tune"))
sb = bk.sb


def rd(p):
    with open(p) as f:
        return f.read()


class Backup(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.saved = (bk.PASS_FILE, bk.STATE, bk.EXTRA_EXCLUDES, bk.same_drive_as_system, bk.shutil.which,
                      sb.log_event, bk.HAND, sb.CONF_PATH)
        bk.PASS_FILE = os.path.join(self.d, "backup-pass")
        bk.STATE = os.path.join(self.d, "backup.json")
        bk.EXTRA_EXCLUDES = os.path.join(self.d, "backup-excludes")
        bk.same_drive_as_system = lambda p: False
        bk.shutil.which = lambda x: "/usr/bin/restic"
        self.events = []
        sb.log_event = lambda kind, user=None, **kw: self.events.append(kind)
        self.repo = os.path.join(self.d, "drive", "restic")
        self.calls = []
        self.rc = {}
        sb.CONF_PATH = os.path.join(self.d, "sharedbox.conf")
        with open(sb.CONF_PATH, "w") as f:
            f.write("MEMORY_LOW=16G\n")

    def tearDown(self):
        (bk.PASS_FILE, bk.STATE, bk.EXTRA_EXCLUDES, bk.same_drive_as_system, bk.shutil.which, sb.log_event, bk.HAND,
         sb.CONF_PATH) = self.saved

    def fake(self, cmd, env=None, **kw):
        self.calls.append(cmd)
        verb = cmd[1]
        if verb == "init":
            with open(os.path.join(env["RESTIC_REPOSITORY"], "config"), "w") as f:
                f.write("x")
        out = json.dumps({"message_type": "summary", "data_added": 5_000_000, "total_files_processed": 42}) \
            if verb == "backup" else ""
        return subprocess.CompletedProcess(cmd, self.rc.get(verb, 0), out, "")

    def go(self, prune=False, hour=12):
        now = time.mktime((2030, 1, 2, hour, 0, 0, 0, 0, -1))
        return bk.cmd_run(type("A", (), {"prune": prune})(), {"BACKUP_DIR": self.repo}, run=self.fake, now=now)

    def test_off_without_backup_dir(self):
        self.assertEqual(bk.cmd_run(type("A", (), {"prune": False})(), {"BACKUP_DIR": ""}, run=self.fake), 0)
        self.assertEqual(self.calls, [])

    def test_first_run_makes_repo_and_password(self):
        self.assertEqual(self.go(), 0)
        self.assertEqual([c[1] for c in self.calls], ["init", "backup"])
        self.assertEqual(stat.S_IMODE(os.stat(bk.PASS_FILE).st_mode), 0o600)
        pw = rd(bk.PASS_FILE)
        st = json.loads(rd(bk.STATE))
        self.assertEqual((st["files"], st["error"]), (42, ""))
        backup = self.calls[1]
        self.assertIn("/etc", backup)
        excl = backup[backup.index("--exclude-file") + 1]
        self.assertFalse(os.path.exists(excl))   # temp file cleaned up
        self.assertEqual(self.go(), 0)            # second run: no init, same password
        self.assertEqual([c[1] for c in self.calls], ["init", "backup", "backup"])
        self.assertEqual(rd(bk.PASS_FILE), pw)

    def test_refuses_system_drive_and_logs_once(self):
        bk.same_drive_as_system = lambda p: True
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.go(), 1)
        self.assertEqual(self.calls, [])
        self.assertIn("system drive", json.loads(rd(bk.STATE))["error"])
        self.assertEqual(self.events, ["backup_failed"])

    def test_never_takes_over_a_folder_or_loses_a_password(self):
        os.makedirs(self.repo)
        with open(os.path.join(self.repo, "photo.jpg"), "w") as f:
            f.write("x")
        self.assertEqual(self.go(), 1)
        self.assertFalse(os.path.exists(bk.PASS_FILE))
        os.unlink(os.path.join(self.repo, "photo.jpg"))
        with open(os.path.join(self.repo, "config"), "w") as f:
            f.write("x")
        self.assertEqual(self.go(), 1)             # a repository, but its password is gone: don't make a new one
        self.assertFalse(os.path.exists(bk.PASS_FILE))
        self.assertIn("missing", json.loads(rd(bk.STATE))["error"])

    def test_partial_snapshot_counts_and_failure_does_not(self):
        self.rc["backup"] = 3
        self.assertEqual(self.go(), 0)
        self.assertTrue(json.loads(rd(bk.STATE))["partial"])
        self.rc["backup"] = 1
        self.assertEqual(self.go(), 1)

    def test_prunes_at_five_or_when_asked(self):
        self.go(hour=12)
        self.assertNotIn("forget", [c[1] for c in self.calls])
        self.go(hour=5)
        self.assertIn("forget", [c[1] for c in self.calls])
        self.calls.clear()
        self.go(prune=True)
        self.assertIn("forget", [c[1] for c in self.calls])

    def test_adopts_hand_made_setup(self):
        hd = os.path.join(self.d, "hand")
        os.makedirs(hd)
        pw = os.path.join(hd, "restic-pass")
        with open(pw, "w") as f:
            f.write("secret-value\n")
        with open(os.path.join(hd, "env"), "w") as f:
            f.write(f"RESTIC_REPOSITORY={self.repo}\nRESTIC_PASSWORD_FILE={pw}\n")
        with open(os.path.join(hd, "excludes"), "w") as f:
            f.write("/home/*/.cache\n/srv/backups/prod\n/home/*/.t3/worktrees\n" + self.repo + "\n")
        units = [os.path.join(hd, "treehouse-backup.service"), os.path.join(hd, "treehouse-backup.timer")]
        script = os.path.join(hd, "treehouse-backup")
        for p in units + [script]:
            open(p, "w").close()
        bk.HAND = {"env": os.path.join(hd, "env"), "excludes": os.path.join(hd, "excludes"), "units": units,
                   "script": script, "timer": "treehouse-backup.timer"}
        calls = []
        self.assertEqual(bk.cmd_adopt(None, run=lambda cmd, **kw: calls.append(cmd)), 0)
        self.assertEqual(rd(bk.PASS_FILE), "secret-value\n")
        self.assertEqual(stat.S_IMODE(os.stat(bk.PASS_FILE).st_mode), 0o600)
        self.assertIn(f"BACKUP_DIR={self.repo}", rd(sb.CONF_PATH))
        extra = rd(bk.EXTRA_EXCLUDES)
        self.assertIn("/srv/backups/prod", extra)
        self.assertNotIn("/home/*/.cache", extra)   # already a default
        self.assertNotIn(".t3/worktrees", extra)     # unpushed agent work: always backed up
        self.assertNotIn("/home/*/.t3/worktrees", bk.EXCLUDES)
        self.assertFalse(any(os.path.exists(p) for p in units + [script]))
        self.assertIn(["systemctl", "disable", "--now", "treehouse-backup.timer"], calls)

    def test_adopt_leaves_a_different_repo_alone(self):
        hd = os.path.join(self.d, "hand")
        os.makedirs(hd)
        pw = os.path.join(hd, "pw")
        open(pw, "w").close()
        with open(os.path.join(hd, "env"), "w") as f:
            f.write(f"RESTIC_REPOSITORY=/elsewhere\nRESTIC_PASSWORD_FILE={pw}\n")
        bk.HAND = {"env": os.path.join(hd, "env"), "excludes": os.path.join(hd, "excludes"),
                   "units": [os.path.join(hd, "u.service")], "script": os.path.join(hd, "s"), "timer": "t.timer"}
        open(bk.HAND["units"][0], "w").close()
        with open(sb.CONF_PATH, "a") as f:
            f.write(f"BACKUP_DIR={self.repo}\n")
        calls = []
        bk.cmd_adopt(None, run=lambda cmd, **kw: calls.append(cmd))
        self.assertEqual(calls, [])
        self.assertFalse(os.path.exists(bk.PASS_FILE))
        self.assertTrue(os.path.exists(bk.HAND["units"][0]))


class TuneCheck(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.saved = (tune.BACKUP_STATE, sb.CONF_PATH)
        tune.BACKUP_STATE = os.path.join(self.d, "backup.json")
        sb.CONF_PATH = os.path.join(self.d, "sharedbox.conf")
        tune.sys.path.insert(0, LIB)

    def tearDown(self):
        tune.BACKUP_STATE, sb.CONF_PATH = self.saved

    def conf(self, text):
        with open(sb.CONF_PATH, "w") as f:
            f.write(text)

    def test_off_is_an_owner_suggestion(self):
        self.conf("BACKUP_DIR=\n")
        r = tune.check_backup()[0]
        self.assertEqual((r["ok"], r["kind"]), (False, "owner"))

    def test_recent_ok_and_stale_or_failing(self):
        self.conf("BACKUP_DIR=/mnt/b/restic\n")
        now = time.time()
        with open(tune.BACKUP_STATE, "w") as f:
            json.dump({"last_ok": now - 600, "error": ""}, f)
        self.assertTrue(tune.check_backup(now)[0]["ok"])
        self.assertFalse(tune.check_backup(now + 4 * 3600)[0]["ok"])
        with open(tune.BACKUP_STATE, "w") as f:
            json.dump({"last_ok": now - 600, "error": "drive not mounted"}, f)
        self.assertFalse(tune.check_backup(now)[0]["ok"])


if __name__ == "__main__":
    unittest.main()
