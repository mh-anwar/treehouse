"""Backups (lib/sharedbox-backup): to a second drive (off without BACKUP_DIR, refuses the system drive, makes the
repository and its password once, never overwrites a password or another folder, keeps partial snapshots, prunes
once a day, takes over a hand-made restic setup), to another machine (rest: with root-only credentials, never
pruned from the source; sftp:), keeping other machines' backups (`box backup serve`: append-only rest-server on the
Tailscale address, a repository and sign-in per machine, daily prune there judged by when each snapshot was first
seen), and the `box tune` check. A fake restic, systemctl and rest-server (one test runs the real restic when it is
installed); no root, no disks, no network.
    python3 -m unittest tests.test_backup -v"""

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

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
import sbproblems  # noqa: E402


def fake_disk(case):
    # Keep host walks and drive capacity out of these fixtures without
    # changing the shared backup module for unrelated tests at import time.
    case.enterContext(mock.patch.object(bk.auto, "estimate", return_value=1000))
    case.enterContext(mock.patch.object(bk.auto, "free_total", return_value=(500 << 30, 1000 << 30)))


def rd(p):
    with open(p) as f:
        return f.read()


def ids(name="oakbox"):
    """The keeper's records for `name`: {snapshot id: {seen, prev, base}}."""
    return json.loads(rd(bk.SEEN_FILE))["machines"][name]["ids"]


class Backup(unittest.TestCase):
    def setUp(self):
        fake_disk(self)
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
        self.help = "  --no-scan   skip the progress estimate"
        sb.CONF_PATH = os.path.join(self.d, "sharedbox.conf")
        with open(sb.CONF_PATH, "w") as f:
            f.write("MEMORY_LOW=16G\n")

    def tearDown(self):
        (bk.PASS_FILE, bk.STATE, bk.EXTRA_EXCLUDES, bk.same_drive_as_system, bk.shutil.which, sb.log_event, bk.HAND,
         sb.CONF_PATH) = self.saved

    def fake(self, cmd, env=None, **kw):
        if cmd[1:] == ["help", "backup"]:
            return subprocess.CompletedProcess(cmd, 0, self.help, "")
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
        # Quiet mode alone still walks every directory twice. A host that
        # downgrades restic must still take its next backup without the flag.
        self.assertIn("--no-scan", backup)
        self.assertIn("/etc", backup)
        excl = backup[backup.index("--exclude-file") + 1]
        self.assertFalse(os.path.exists(excl))   # temp file cleaned up
        self.help = "older backup command"
        self.assertEqual(self.go(), 0)            # second run: no init, same password
        self.assertNotIn("--no-scan", self.calls[-1])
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


class Fake:
    """restic and systemctl: records every call (setpriv's prefix noted and stripped) with the environment it got."""

    def __init__(self):
        self.calls, self.envs, self.users, self.inputs, self.rc, self.err, self.out = [], [], [], [], {}, {}, {}
        self.raw, self.locked = [], []
        self.snapshots = []   # what `restic snapshots` lists (a forget takes them out, and their files)
        self.active = False

    def __call__(self, cmd, env=None, input=None, **kw):
        cmd = list(cmd)
        if cmd[1:] == ["help", "backup"]:
            return subprocess.CompletedProcess(cmd, 0, "--no-scan", "")
        self.users.append("sbbackup" if cmd[0] == "setpriv" else "root")
        self.locked.append(self.lock_held())
        if cmd[0] == "setpriv":
            cmd = cmd[cmd.index("--") + 1:]
        self.raw.append(list(cmd))
        self.inputs.append(input)
        if cmd[1:3] == ["--password-command", "/usr/bin/cat"]:   # the keeper's restic: password on stdin
            cmd = [cmd[0]] + [a for a in cmd[3:] if a != "--no-cache"]
        self.calls.append(cmd)
        self.envs.append(dict(env or {}))
        if cmd[0] == "systemctl":
            if cmd[1] == "is-active":
                return subprocess.CompletedProcess(cmd, 0 if self.active else 3, "", "")
            if cmd[1] == "restart":
                self.active = True
            return subprocess.CompletedProcess(cmd, 0, "", "")
        verb = " ".join(cmd[1:3]) if cmd[1] == "cat" else cmd[1]
        if verb == "init" and env and env.get("RESTIC_REPOSITORY", "").startswith("/"):
            for sub in ("", "snapshots"):
                os.makedirs(os.path.join(env["RESTIC_REPOSITORY"], sub), exist_ok=True)
            with open(os.path.join(env["RESTIC_REPOSITORY"], "config"), "w") as f:
                f.write("x")
        if verb == "forget" and not self.rc.get("forget"):
            ids = {a for a in cmd if re.fullmatch(r"[0-9a-f]{64}", a)}
            self.snapshots = [x for x in self.snapshots if x["id"] not in ids]
            for i in ids:
                os.unlink(os.path.join(env["RESTIC_REPOSITORY"], "snapshots", i))
        out = self.out.get(verb, "")
        if verb == "snapshots" and not out:
            out = json.dumps(self.snapshots)
        if verb == "backup" and not out:
            out = json.dumps({"message_type": "summary", "data_added": 1_000_000, "total_files_processed": 7})
        return subprocess.CompletedProcess(cmd, self.rc.get(verb, 0), out, self.err.get(verb, ""))

    @staticmethod
    def lock_held():
        """Whether someone holds the keeper's lock right now (restic must never run under it)."""
        import fcntl
        if not os.path.exists(bk.SERVE_LOCK):
            return False
        fd = os.open(bk.SERVE_LOCK, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def verbs(self):
        return [c[1] if c[0] != "systemctl" else "systemctl " + c[1] for c in self.calls]


class Base(unittest.TestCase):
    URL = "rest:http://100.64.0.2:8484/oakbox/"

    def setUp(self):
        fake_disk(self)
        self.d = tempfile.mkdtemp()
        names = ("PASS_FILE", "STATE", "EXTRA_EXCLUDES", "REMOTE_FILE", "SERVE_ETC", "SERVE_DROPIN", "SERVE_STATE",
                 "REST_SERVER", "SERVE_LIB", "SERVE_CACHE", "SEEN_FILE", "SERVE_LOCK", "HTPASSWD", "SERVE_DROPINS",
                 "same_drive_as_system", "check_serve_dir", "serve_ids", "reachable", "this_machine", "own_tree",
                 "uptime")
        self.saved = {n: getattr(bk, n) for n in names}
        self.saved_sb = (sb.log_event, sb.CONF_PATH, sb.tailscale_ip4, bk.shutil.which)
        for n in names[:12]:
            setattr(bk, n, os.path.join(self.d, n.lower()))
        self.owned = []
        bk.own_tree = lambda path, uid, gid: self.owned.append(path)
        bk.HTPASSWD = os.path.join(bk.SERVE_LIB, "htpasswd")
        bk.SERVE_DROPINS = {u: os.path.join(self.d, u + ".d", "paths.conf") for u in self.saved["SERVE_DROPINS"]}
        open(bk.REST_SERVER, "w").close()
        bk.same_drive_as_system = lambda p: False
        bk.check_serve_dir = lambda d: None
        bk.serve_ids = lambda run=None: (os.getuid(), os.getgid())
        self.up = True
        bk.reachable = lambda host, port, timeout=5: self.up
        bk.uptime = lambda: 86400.0  # up a day: a keeper that isn't answering fails at once
        self.me = "oakbox"
        bk.this_machine = lambda: self.me
        bk.shutil.which = lambda x: "/usr/bin/restic"
        sb.tailscale_ip4 = lambda: "100.64.0.2"
        self.events = []
        sb.log_event = lambda kind, user=None, **kw: self.events.append(kind)
        sb.CONF_PATH = os.path.join(self.d, "sharedbox.conf")
        with open(sb.CONF_PATH, "w") as f:
            f.write("MEMORY_LOW=16G\nBOXES=birchbox=100.64.0.2 oakbox=100.64.0.3\n")
        self.run = Fake()

    def tearDown(self):
        for n, v in self.saved.items():
            setattr(bk, n, v)
        sb.log_event, sb.CONF_PATH, sb.tailscale_ip4, bk.shutil.which = self.saved_sb

    def conf(self, **kw):
        sb.set_config(kw)

    def go(self, repo, hour=12, prune=False):
        now = time.mktime((2030, 1, 2, hour, 0, 0, 0, 0, -1))
        return bk.cmd_run(type("A", (), {"prune": prune})(), {"BACKUP_DIR": repo}, run=self.run, now=now)

    def remote(self, url=URL, **extra):
        bk.write_secret_json(bk.REMOTE_FILE, {"url": url, "user": "oakbox", "password": "restpw-abcdefgh",
                                              "repo_password": "repopw-abcdefgh", **extra})


class RemoteSource(Base):
    def test_rest_backs_up_with_root_only_credentials_and_never_prunes(self):
        self.remote()
        self.assertEqual(stat.S_IMODE(os.stat(bk.REMOTE_FILE).st_mode), 0o600)
        self.assertEqual(self.go(self.URL, hour=5, prune=True), 0)
        self.assertEqual(self.run.verbs(), ["backup"])          # no init (the target made it), no forget/prune
        env = self.run.envs[0]
        self.assertEqual(env["RESTIC_REPOSITORY"], "rest:http://oakbox:restpw-abcdefgh@100.64.0.2:8484/oakbox/")
        self.assertEqual(env["RESTIC_PASSWORD"], "repopw-abcdefgh")
        self.assertNotIn("RESTIC_PASSWORD_FILE", env)
        self.assertFalse(any("restpw" in a or "repopw" in a for a in self.run.calls[0]))   # never in argv
        st = json.loads(rd(bk.STATE))
        self.assertEqual((st["kind"], st["pruned_by"], st["error"]), ("rest", "target", ""))
        self.assertFalse(os.path.exists(bk.PASS_FILE))

    def test_rest_fails_fast_when_the_keeper_is_down(self):
        self.remote()
        self.up = False
        clock = [60.0]                                          # right after startup: waits, then gives up
        bk.uptime = lambda: clock[0]
        with mock.patch.object(bk.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertEqual(self.go(self.URL), 1)
        self.assertEqual(clock[0], bk.BOOT_GRACE)
        bk.uptime = lambda: 86400.0
        self.assertEqual(self.go(self.URL), 1)
        self.assertEqual(self.run.calls, [])                    # restic never started (it would retry for minutes)
        self.assertIn("isn't answering", json.loads(rd(bk.STATE))["error"])

    def test_space_is_checked_after_the_network_returns(self):
        self.remote()
        self.up = False
        bk.uptime = lambda: 30
        def room(*args, **kwargs):
            return "no room after reconnect" if self.up else ""
        with mock.patch.object(bk.time, "sleep", lambda seconds: setattr(self, "up", True)), \
                mock.patch.object(bk.auto, "no_room", side_effect=room) as check:
            self.assertEqual(self.go(self.URL), 1)
            check.assert_called_once()
        self.assertTrue(self.up)
        self.assertIn("no room after reconnect", json.loads(rd(bk.STATE))["error"])
        self.assertEqual(self.run.calls, [])

    def test_right_after_startup_it_waits_for_the_network(self):
        """A backup the timer missed runs at startup, before Wi-Fi and Tailscale are up: every keeper looked down."""
        clock, answers = [40.0], iter([False, False, True])

        def wait(s):
            clock[0] += s
        bk.reachable = lambda host, port, timeout=5: next(answers)
        self.assertTrue(bk.reachable_soon("100.64.0.2", 8484, up=lambda: clock[0], sleep=wait))
        self.assertEqual(clock[0], 60.0)                       # two waits, then it answered
        bk.reachable = lambda host, port, timeout=5: False
        self.assertFalse(bk.reachable_soon("100.64.0.2", 8484, up=lambda: clock[0], sleep=wait))
        self.assertEqual(clock[0], bk.BOOT_GRACE)              # gave up when the startup grace ended
        waited = []
        self.assertFalse(bk.reachable_soon("100.64.0.2", 8484, up=lambda: 86400.0, sleep=waited.append))
        self.assertEqual(waited, [])                            # up a day: no wait at all

    def test_a_keepers_prune_lock_is_recorded_so_the_alert_waits_it_out(self):
        self.remote()
        self.run.rc["backup"] = 11
        self.run.err["backup"] = "unable to create lock in backend: repository is already locked by PID 7 on oakbox"
        self.assertEqual(self.go(self.URL, hour=12), 1)
        since = json.loads(rd(bk.STATE))["locked_since"]
        self.assertEqual(self.go(self.URL, hour=13), 1)
        self.assertEqual(json.loads(rd(bk.STATE))["locked_since"], since)   # when the run of lock failures began
        self.run.rc["backup"], self.run.err["backup"] = 1, "Fatal: unable to open config file"
        self.go(self.URL, hour=14)
        self.assertNotIn("locked_since", json.loads(rd(bk.STATE)))          # any other failure counts as before

    def test_rest_without_or_with_wrong_credentials_fails_and_secrets_are_scrubbed(self):
        self.assertEqual(self.go(self.URL), 1)
        self.assertIn("box backup to", json.loads(rd(bk.STATE))["error"])
        self.remote(url="rest:http://100.64.0.9:8484/oakbox/")
        self.assertEqual(self.go(self.URL), 1)
        self.assertIn("not " + self.URL, json.loads(rd(bk.STATE))["error"])
        self.remote()
        self.run.rc["backup"], self.run.err["backup"] = 1, "Fatal: http://oakbox:restpw-abcdefgh@x: 401 repopw-abcdefgh"
        self.assertEqual(self.go(self.URL), 1)
        err = json.loads(rd(bk.STATE))["error"]
        self.assertNotIn("restpw", err)
        self.assertNotIn("repopw", err)

    def test_only_tailscale_http_rest_and_plain_sftp_addresses(self):
        for bad in ("rest:https://100.64.0.2:8484/oakbox/", "rest:http://192.168.1.5:8000/oakbox/",
                    "rest:http://100.64.0.2:8484/", "s3:s3.amazonaws.com/bucket", "relative/dir",
                    "sftp:host:/x;rm -rf /"):
            self.assertIsNone(bk.repo_kind(bad), bad)
        self.assertEqual(bk.repo_kind("sftp:bob@nas:/srv/restic"), "sftp")
        self.assertEqual(self.go("rest:http://192.168.1.5:8000/x/"), 1)
        self.assertEqual(self.run.calls, [])

    def test_sftp_makes_its_repository_once_and_prunes_itself(self):
        repo = "sftp:bob@nas:/srv/restic"
        self.run.rc["cat config"] = 1
        self.assertEqual(self.go(repo), 0)
        self.assertEqual(self.run.verbs(), ["cat", "init", "backup"])
        self.assertEqual(self.run.envs[0]["RESTIC_PASSWORD_FILE"], bk.PASS_FILE)
        self.assertTrue(os.path.exists(bk.PASS_FILE))
        self.run.calls.clear()
        self.assertEqual(self.go(repo, hour=5), 0)
        self.assertEqual(self.run.verbs(), ["backup", "unlock", "forget"])
        os.unlink(bk.PASS_FILE)                 # made by this machine for that address: never silently remade
        self.assertEqual(self.go(repo), 1)

    def test_own_prune_waits_for_locks_and_a_failure_is_reported(self):
        os.makedirs(os.path.join(self.d, "drive"))
        repo = os.path.join(self.d, "drive", "restic")
        self.assertEqual(self.go(repo, hour=5), 0)
        forget = next(c for c in self.run.calls if c[1] == "forget")
        self.assertEqual(forget[2:4], ["--retry-lock", "30m"])
        self.run.rc["forget"] = 1
        self.assertEqual(self.go(repo, hour=5), 0)              # the backup itself still counts
        self.assertIn("failed", json.loads(rd(bk.STATE))["prune_error"])
        self.go(repo, hour=5)
        self.assertEqual(self.events.count("backup_prune_failed"), 1)

    def test_status_asks_the_remote_for_its_newest_snapshot_quickly(self):
        self.remote()
        self.conf(BACKUP_DIR=self.URL)
        self.run.out["snapshots"] = json.dumps([{"time": "2030-01-02T03:04:05.123456789+00:00", "hostname": "x"}])
        d = bk.status_data(self.run, live=True)
        self.assertEqual((d["kind"], d["where"]), ("rest", "birchbox"))
        self.assertEqual(d["remote_last"], 1893553445.123456)
        self.assertIn("--host", self.run.calls[0])
        self.assertIn("newest snapshot there", bk.status_text(d))
        self.run.rc["snapshots"] = 1
        self.assertIn("didn't answer", bk.status_text(bk.status_data(self.run, live=True)))
        self.up = False
        self.run.calls.clear()
        self.assertIn("isn't answering", bk.status_text(bk.status_data(self.run, live=True)))
        self.assertEqual(self.run.calls, [])                    # down: restic isn't even started
        self.assertNotIn("remote_last", bk.status_data(self.run, live=False))   # not root: the notes only
        self.assertLessEqual(bk.REMOTE_TIMEOUT, 20)


class Serve(Base):
    def setUp(self):
        super().setUp()
        self.addCleanup(shutil.rmtree, self.d)
        self.dir = os.path.join(self.d, "machines")
        self.conf(BACKUP_SERVE_DIR=self.dir)

    def systemctl(self):
        return [c[1:] for c in self.run.calls if c[0] == "systemctl"]

    def snap(self, name, sid, claimed, tags=("hourly",), host=None):
        """A snapshot file in `name`'s repository, and what restic lists for it (the time it claims)."""
        p = os.path.join(self.dir, name, "snapshots", sid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        return {"id": sid, "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(claimed)) +
                time.strftime("%z", time.localtime(claimed))[:3] + ":" + time.strftime("%z", time.localtime(claimed))[3:],
                "hostname": host or name, "tags": list(tags)}

    def test_apply_writes_address_quota_and_starts_once(self):
        v = os.statvfs(self.d)      # one reading for the code and the test: other jobs write to this disk meanwhile
        with mock.patch.object(bk.os, "statvfs", lambda d: v):
            res = bk.serve_apply(self.run)
        self.assertTrue(res["ok"])
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        env = bk.read_env(os.path.join(bk.SERVE_ETC, "env"))
        self.assertEqual((env["BACKUP_SERVE_DIR"], env["BACKUP_SERVE_LISTEN"]), (self.dir, "100.64.0.2:8484"))
        auto = int(env["BACKUP_SERVE_MAX_BYTES"])
        self.assertLessEqual(auto, max(1 << 30, v.f_blocks * v.f_frsize // 2))
        self.assertLessEqual(auto, max(1 << 30, int(v.f_bavail * v.f_frsize * 0.9)))
        self.assertEqual(json.loads(rd(bk.SERVE_STATE))["auto_max"], auto)    # worked out once, then kept
        self.assertTrue(os.path.exists(os.path.join(self.dir, bk.SERVE_MARK)))
        prune_dropin = rd(bk.SERVE_DROPINS["sharedbox-backup-prune.service"])
        self.assertIn("MemoryMax=6G", prune_dropin)
        self.assertEqual(stat.S_IMODE(os.stat(bk.HTPASSWD).st_mode), 0o640)     # readable by the server's account
        for dropin in bk.SERVE_DROPINS.values():
            self.assertIn(f"RequiresMountsFor={self.dir}\n", rd(dropin))
            self.assertIn(f"ReadWritePaths={self.dir}\n", rd(dropin))
        sc = self.systemctl()
        self.assertIn(["enable", bk.PRUNE_TIMER, bk.CHECK_TIMER, bk.SERVE_UNIT], sc)
        self.assertIn(["restart", bk.SERVE_UNIT], sc)
        self.assertEqual(json.loads(rd(bk.SERVE_STATE))["listen"], "100.64.0.2:8484")
        self.run.calls.clear()
        bk.serve_apply(self.run)                         # nothing changed: no restart, no reload
        self.assertFalse([c for c in self.systemctl() if c[0] in ("restart", "reload", "daemon-reload")])
        self.conf(BACKUP_SERVE_MAX_GB="200")
        bk.serve_apply(self.run)
        self.assertEqual(bk.read_env(os.path.join(bk.SERVE_ETC, "env"))["BACKUP_SERVE_MAX_BYTES"], str(200 << 30))
        self.assertIn(["restart", bk.SERVE_UNIT], self.systemctl())

    def test_idle_check_defers_for_locks_clients_and_unreadable_socket_table(self):
        locks = os.path.join(self.dir, "oakbox", "locks")
        os.makedirs(locks)
        tcp = os.path.join(self.d, "tcp")
        self.assertFalse(bk.serve_idle(self.dir, 8484, tcp))
        listener = "header\n0: 02004064:2124 00000000:0000 0A 00000000:00000000\n"
        bk.write_if_changed(tcp, listener)
        self.assertTrue(bk.serve_idle(self.dir, 8484, tcp))
        bk.write_if_changed(os.path.join(locks, "held"), "")
        self.assertFalse(bk.serve_idle(self.dir, 8484, tcp))
        os.unlink(os.path.join(locks, "held"))
        bk.write_if_changed(tcp, listener + "1: 02004064:2124 03004064:4567 01 00000000:00000000\n")
        self.assertFalse(bk.serve_idle(self.dir, 8484, tcp))

    def test_timer_grows_automatic_limit_only_when_idle_and_rolls_back_on_failure(self):
        g = 1 << 30
        bk.save_serve_state({"auto_max_dir": self.dir, "auto_max": 450*g})
        bk.serve_apply(self.run)
        self.run.calls.clear()
        env = os.path.join(bk.SERVE_ETC, "env")
        original = rd(env)
        check = mock.Mock(action="check")
        with mock.patch.object(bk, "folder_bytes", return_value=400*g), mock.patch.object(bk, "serve_idle") as idle:
            bk.serve_status(True, self.run)  # a status read must not apply a limit
            idle.assert_not_called()
            self.conf(BACKUP_SERVE_MAX_GB="450")
            self.assertEqual(bk.cmd_serve(check, self.run), 0)
            idle.assert_not_called()
            self.conf(BACKUP_SERVE_MAX_GB="")
            idle.side_effect = [False, True, False]  # active initially, then a client arrives during the recount
            for _ in range(2):
                self.assertEqual(bk.cmd_serve(check, self.run), 0)
            self.assertNotIn(["try-restart", bk.SERVE_UNIT], self.systemctl())
            self.assertEqual(rd(env), original)
            idle.side_effect = None
            idle.return_value = True

            def failed(cmd, **kw):
                if cmd[1] == "try-restart":
                    return subprocess.CompletedProcess(cmd, 1)
                return self.run(cmd, **kw)

            self.assertEqual(bk.cmd_serve(check, failed), 1)
            self.assertEqual(rd(env), original)
            self.assertEqual(bk.serve_state()["max_bytes"], 450*g)
            for _ in range(2):
                self.assertEqual(bk.cmd_serve(check, self.run), 0)
            self.assertEqual(self.systemctl().count(["try-restart", bk.SERVE_UNIT]), 1)
            self.assertEqual(bk.read_env(env)["BACKUP_SERVE_MAX_BYTES"], str(600*g))
            self.assertEqual(bk.serve_state()["max_bytes"], 600*g)
            self.assertEqual(bk.serve_max_bytes(self.dir), 600*g)
            self.assertIn("backup_limit_grown", self.events)
            bk.serve_apply(self.run)
            self.assertEqual(self.systemctl().count(["try-restart", bk.SERVE_UNIT]), 1)
            self.assertEqual(bk.serve_state()["max_bytes"], 600*g)

    def test_needs_tailscale_and_never_listens_elsewhere(self):
        sb.tailscale_ip4 = lambda: None
        with self.assertRaises(ValueError):
            bk.serve_apply(self.run)
        self.assertFalse([c for c in self.systemctl() if c[0] == "restart"])

    def test_off_without_a_folder(self):
        self.conf(BACKUP_SERVE_DIR="")
        bk.serve_apply(self.run)
        self.assertEqual(self.systemctl(), [["disable", "--now", bk.SERVE_UNIT, bk.PRUNE_TIMER, bk.CHECK_TIMER]])

    def test_on_nixos_units_are_enabled_by_files_and_through_the_given_runner(self):
        attached = sbtestenv.on_nixos(self)
        dropin = os.path.join(attached, "{}.target.d", "50-sharedbox-enable-{}.conf")
        wants = [dropin.format("timers", bk.PRUNE_TIMER), dropin.format("timers", bk.CHECK_TIMER),
                 dropin.format("multi-user", bk.SERVE_UNIT)]
        bk.serve_apply(self.run)
        self.assertEqual([p for p in wants if not os.path.exists(p)], [])
        sc = self.systemctl()
        self.assertIn(["daemon-reload"], sc)
        self.assertIn(["restart", bk.SERVE_UNIT], sc)
        self.assertFalse([c for c in sc if c[0] == "enable"])     # /etc/systemd/system is read-only there
        self.conf(BACKUP_SERVE_DIR="")
        self.run.calls.clear()
        bk.serve_apply(self.run)
        self.assertEqual([p for p in wants if os.path.exists(p)], [])
        self.assertIn(["stop", bk.SERVE_UNIT, bk.PRUNE_TIMER, bk.CHECK_TIMER], self.systemctl())

    def test_allow_runs_restic_as_the_server_account_and_key_round_trip(self):
        bk.serve_apply(self.run)
        res = bk.serve_allow("oakbox", run=self.run)
        self.assertTrue(res["ok"], res)
        self.assertIn("box backup to oakbox", res["message"].replace(self.me, "oakbox"))
        repo = os.path.join(self.dir, "oakbox")
        i = next(i for i, c in enumerate(self.run.calls) if c[1:2] == ["init"])
        self.assertEqual(self.run.users[i], bk.SERVE_USER)       # the folder keeps one owner
        self.assertEqual(self.run.envs[i]["RESTIC_REPOSITORY"], repo)
        rec = json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(bk.SERVE_ETC, "oakbox.json")).st_mode), 0o600)
        # the password goes on stdin: any process of the server's account could read the environment
        self.assertEqual(self.run.inputs[i], rec["repo_password"])
        self.assertEqual(self.run.raw[i][1:3], ["--password-command", "/usr/bin/cat"])
        self.assertFalse([k for k in self.run.envs[i] if k.startswith("RESTIC_PASSWORD")])
        self.assertNotIn(rec["repo_password"], " ".join(self.run.raw[i]))
        sha = base64.b64encode(hashlib.sha1(rec["password"].encode()).digest()).decode()
        self.assertEqual(rd(bk.HTPASSWD).strip(), f"oakbox:{{SHA}}{sha}")
        self.assertIn(["reload", bk.SERVE_UNIT], self.systemctl())   # new sign-in: SIGHUP, no restart
        key = bk.serve_key("oakbox")
        blob = bk.parse_key(key)
        self.assertEqual(blob["url"], "rest:http://100.64.0.2:8484/oakbox/")
        # on oakbox: checks it opens, then stores it root-only and points BACKUP_DIR there
        self.run.calls.clear()
        self.run.envs.clear()
        asked = []
        bk.reachable = lambda host, port, timeout=5: asked.append((host, port)) or self.up
        res = bk.use_remote(key + "\n", "birchbox", self.run)
        self.assertTrue(res["ok"])
        # the keeper's port, not a piece of its address (BOX_IP_RE's own groups once shifted the numbering)
        self.assertEqual(asked, [("100.64.0.2", "8484")])
        self.assertEqual(bk.where(blob["url"]), "birchbox")
        self.assertEqual(self.run.calls[0][1:3], ["cat", "config"])
        self.assertIn("oakbox:" + rec["password"] + "@100.64.0.2", self.run.envs[0]["RESTIC_REPOSITORY"])
        self.assertIn(f"BACKUP_DIR={blob['url']}", rd(sb.CONF_PATH))
        self.assertEqual(bk.remote_creds(blob["url"])["repo_password"], rec["repo_password"])

    def test_use_refuses_another_machines_key_a_wrong_keeper_a_down_keeper_or_a_bad_key(self):
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        key = bk.serve_key("oakbox")
        self.conf(BACKUP_DIR="")
        self.me = "ashbox"
        with self.assertRaisesRegex(ValueError, "for oakbox, and this machine is ashbox"):
            bk.use_remote(key, "birchbox", self.run)
        self.me = "oakbox"
        with self.assertRaisesRegex(ValueError, "oakbox is 100.64.0.3"):
            bk.use_remote(key, "oakbox", self.run)
        self.up = False
        self.run.calls.clear()
        with self.assertRaisesRegex(ValueError, "isn't answering"):
            bk.use_remote(key, "birchbox", self.run)
        self.assertEqual(self.run.calls, [])
        self.up = True
        self.run.rc["cat config"] = 1
        with self.assertRaises(ValueError):
            bk.use_remote(key, "birchbox", self.run)
        with self.assertRaises(ValueError):
            bk.use_remote("treehouse-backup:bm9wZQ==", "birchbox", self.run)
        self.assertFalse(os.path.exists(bk.REMOTE_FILE))
        self.assertIn("BACKUP_DIR=\n", rd(sb.CONF_PATH))

    def test_a_long_valid_key_is_accepted(self):
        blob = {"url": self.URL, "user": "oakbox", "password": "p" * 200, "repo_password": "r" * 200}
        key = bk.KEY_PREFIX + base64.urlsafe_b64encode(json.dumps(blob).encode()).decode()
        self.assertGreater(len(key), 600)
        self.assertEqual(bk.parse_key(key)["repo_password"], "r" * 200)
        self.assertNotIn("[:2000]", rd(os.path.join(LIB, "sharedbox-backup")))

    def test_an_existing_folder_is_never_taken_over(self):
        bk.serve_apply(self.run)
        os.makedirs(os.path.join(self.dir, "ashbox"))
        with self.assertRaisesRegex(ValueError, "already exists"):
            bk.serve_allow("ashbox", run=self.run)
        self.assertFalse(hasattr(bk, "REUSE") or "reuse" in bk.serve_allow.__code__.co_varnames)

    def test_deny_keeps_data_and_drops_the_sign_in(self):
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        bk.serve_deny("oakbox", run=self.run)
        self.assertEqual(rd(bk.HTPASSWD), "")
        self.assertTrue(os.path.exists(os.path.join(self.dir, "oakbox", "config")))
        with self.assertRaises(ValueError):
            bk.serve_key("oakbox")
        bk.serve_allow("oakbox", run=self.run)              # back, same repository and password
        self.assertIn("oakbox:{SHA}", rd(bk.HTPASSWD))

    def prune_setup(self):
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        for lst in (self.run.calls, self.run.envs, self.run.users, self.run.inputs, self.run.raw):
            lst.clear()

    def forgotten(self):
        return {x for c in self.run.calls if c[1] == "forget" for x in c[2:] if re.fullmatch(r"[0-9a-f]{64}", x)}

    def arrive(self, batches):
        """Keep real snapshot files and the first and last on-disk checks. Replay intervening
        arrivals with the same recorder, without walking the growing repository for every batch."""
        seen = None
        for i, (at, snaps) in enumerate(sorted(batches, key=lambda b: b[0])):
            self.run.snapshots += [self.snap("oakbox", sid, claimed, tags) for sid, claimed, tags in snaps]
            if i == 0 or i == len(batches) - 1:
                if seen is not None:
                    bk.save_seen(seen)
                bk.serve_refresh(at)
            else:
                if seen is None:
                    seen, problem, _ = bk.load_seen()
                    self.assertFalse(problem)
                bk.record_seen(seen, "oakbox", {s["id"] for s in self.run.snapshots}, at)

    def history(self, now, days=40, p="0"):
        """An honest machine: a backup an hour for `days` days, noted by the keeper's check every 6 hours. IDs
        start with `p`."""
        out = []
        for h6 in range(days * 4, -1, -1):
            at = now - h6 * 6 * 3600
            out.append((at, [(f"{p}{h6:031x}{k:032x}", at - k * 3600 - 300, ("hourly",)) for k in range(6)]))
        return out

    def prune_at(self, now):
        self.run.calls.clear()
        rc = bk.serve_prune(self.run, now=now)
        return rc, self.forgotten(), json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]

    def honest(self, now):
        """What an honest machine's history alone would lose: the reference for every attack."""
        self.prune_setup()
        self.arrive(self.history(now))
        rc, gone, p = self.prune_at(now)
        self.assertEqual((rc, p["odd"]), (0, 0))
        self.assertTrue(gone)
        self.tearDown()
        self.setUp()
        self.prune_setup()
        return gone

    def test_24_fakes_dated_in_the_future_cost_no_real_snapshot(self):
        """A broken-into machine uploads 24 snapshots dated in the future, so that keep-24-hourly would keep only
        them. They fill no slot and are never forgotten; the real history loses exactly what it would anyway."""
        now = time.time()
        ref = self.honest(now)
        fakes = [(f"f{i:063x}", now + (i + 1) * 86400, ("hourly",)) for i in range(24)]
        self.arrive(self.history(now) + [(now, fakes)])
        rc, gone, p = self.prune_at(now)
        self.assertEqual(rc, 0)
        self.assertEqual(gone, ref)
        self.assertEqual((p["odd"], p["ok"]), (24, True))
        self.assertIn("24 snapshot(s) dated far from when they arrived", p["warning"])
        self.assertEqual(self.events.count("backup_odd_snapshots"), 1)
        self.prune_at(now + 3600)                           # reported once, not every day
        self.assertEqual(self.events.count("backup_odd_snapshots"), 1)

    def test_25_backdated_fakes_in_a_burst_cost_no_real_snapshot(self):
        """25 snapshots claiming to be 15 to 40 days old, all sent now: they'd fill the old daily/weekly/monthly
        slots of real ones. Dated more than a day before they arrived: never counted, never forgotten."""
        now = time.time()
        ref = self.honest(now)
        fakes = [(f"b{i:063x}", now - (15 + i) * 86400, ("hourly",)) for i in range(25)]
        self.arrive(self.history(now) + [(now, fakes)])
        rc, gone, p = self.prune_at(now)
        self.assertEqual((rc, gone, p["odd"]), (0, ref, 25))
        self.assertIn(time.strftime("%Y-%m-%d", time.localtime(now - 39 * 86400)), p["warning"])   # their dates
        # 14 days on, the honest history's own thinning goes on and the fakes are still there
        self.arrive(self.history(now + 14 * 86400, days=14, p="a")[1:])
        rc, gone, p = self.prune_at(now + 14 * 86400)
        self.assertEqual((rc, p["odd"]), (0, 25))
        self.assertTrue(gone)
        self.assertFalse({x for x in gone if x[0] == "b"})

    def test_a_copied_folder_or_moved_file_times_change_nothing(self):
        """cp -r (every file gets the copy's time) or times 2 s apart: retention never looks at file times."""
        now = time.time()
        ref = self.honest(now)
        self.arrive(self.history(now))
        seen = rd(bk.SEEN_FILE)
        snaps = os.path.join(self.dir, "oakbox", "snapshots")
        for k, fn in enumerate(sorted(os.listdir(snaps))):
            os.utime(os.path.join(snaps, fn), (now + 2 * k, now + 2 * k))
        bk.serve_refresh(now)
        self.assertEqual(rd(bk.SEEN_FILE), seen)
        copy = os.path.join(self.d, "copy")
        subprocess.run(["cp", "-r", os.path.join(self.dir, "oakbox"), copy], check=True)
        os.rename(os.path.join(self.dir, "oakbox"), os.path.join(self.d, "orig"))
        os.rename(copy, os.path.join(self.dir, "oakbox"))
        bk.serve_refresh(now)
        self.assertEqual(rd(bk.SEEN_FILE), seen)
        rc, gone, p = self.prune_at(now)
        self.assertEqual((rc, gone, p["odd"]), (0, ref, 0))

    def test_an_unreadable_folder_changes_no_record(self):
        """The drive isn't mounted, or the repository can't be read: records stay as they are, nothing is
        forgotten, and it's said; once it's back, pruning goes on."""
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now))
        seen = rd(bk.SEEN_FILE)
        mark = os.path.join(self.dir, bk.SERVE_MARK)
        os.rename(mark, mark + ".x")                        # unmounted: the empty mount point has no mark
        st = bk.serve_refresh(now + 3600)
        self.assertEqual(rd(bk.SEEN_FILE), seen)
        self.assertIn("mounted", st["machines"]["oakbox"]["unreadable"])
        rc, gone, p = self.prune_at(now + 3600)
        self.assertEqual((rc, gone), (1, set()))
        self.assertNotIn("snapshots", self.run.verbs())
        self.assertEqual(rd(bk.SEEN_FILE), seen)
        os.rename(mark + ".x", mark)
        snaps = os.path.join(self.dir, "oakbox", "snapshots")
        os.rename(snaps, snaps + ".x")                      # mounted, but the listing fails
        bk.serve_refresh(now + 3600)
        self.assertEqual(rd(bk.SEEN_FILE), seen)
        os.rename(snaps + ".x", snaps)
        self.run.rc["snapshots"] = 1                        # restic can't list: records kept too
        rc, gone, _p = self.prune_at(now + 3600)
        self.assertEqual((rc, gone), (1, set()))
        self.run.rc["snapshots"] = 0
        rc, gone, p = self.prune_at(now + 3600)
        self.assertEqual((rc, p["ok"]), (0, True))
        self.assertTrue(gone)
        left = ids()
        self.assertFalse(gone & set(left))                  # records go only for what was forgotten here
        self.assertEqual(len(left), len(json.loads(seen)["machines"]["oakbox"]["ids"]) - len(gone))

    def test_three_honest_backups_in_one_second_keep_pruning_going(self):
        self.prune_setup()
        now = time.time()
        burst = [(f"c{i:063x}", now - 1, ("hourly",)) for i in range(3)]
        self.arrive(self.history(now) + [(now, burst)])
        rc, gone, p = self.prune_at(now)
        self.assertEqual((rc, p["odd"], p["warning"]), (0, 0, ""))
        self.assertTrue(gone)

    def test_existing_repository_is_the_baseline(self):
        """Serving set up on a folder that already holds snapshots (no records file yet): what is there is taken
        at its word (except a date later than now), logged, and nothing is forgotten for 14 days from then;
        snapshots that come later are judged."""
        self.prune_setup()
        os.unlink(bk.SEEN_FILE)
        now = time.time()
        old = [(f"{h:064x}", now - h * 3600, ("hourly",)) for h in range(24 * 60)]
        future = [("d" * 64, now + 20 * 86400, ("hourly",))]          # already there, dated later than now
        self.arrive([(now, old + future)])
        self.assertEqual(self.events.count("backup_records_started"), 1)
        rec = ids()
        self.assertTrue(all(r["base"] for r in rec.values()))
        rc, gone, p = self.prune_at(now)
        self.assertEqual((rc, gone, p["odd"]), (0, set(), 1))      # the future one isn't trusted even now
        fakes = [(f"f{i:063x}", now + 30 * 86400, ("hourly",)) for i in range(3)]
        self.arrive([(now + 3600, fakes)])
        self.assertFalse(ids()["f" + "0" * 63]["base"])
        rc, gone, p = self.prune_at(now + 15 * 86400)
        self.assertEqual((rc, p["odd"]), (0, 4))
        kept = len(old) - len(gone)
        self.assertTrue(10 <= kept <= 38, kept)              # thinned by the times they claim
        self.assertFalse({x for x in gone if x[0] == "f"})

    def test_a_new_repository_has_no_baseline(self):
        self.prune_setup()
        self.assertEqual(ids(), {})
        now = time.time()
        self.arrive([(now, [("f" * 64, now - 40 * 86400, ("hourly",))])])
        self.assertFalse(ids()["f" * 64]["base"])
        self.assertEqual(stat.S_IMODE(os.stat(bk.SEEN_FILE).st_mode), 0o600)

    def test_unusable_records_stop_recording_and_pruning_and_are_never_overwritten(self):
        """The records are the only evidence of when each backup arrived. If they were taken as missing, the next
        check would take every snapshot there, fakes included, as the baseline."""
        now = time.time()
        for spoil in ("wrong mode", "not json", "not the format", "unreadable"):
            with self.subTest(spoil):
                self.tearDown()
                self.setUp()
                self.prune_setup()
                self.arrive(self.history(now, days=20))
                good = rd(bk.SEEN_FILE)
                if spoil == "wrong mode":
                    os.chmod(bk.SEEN_FILE, 0o644)
                elif spoil == "not json":
                    with open(bk.SEEN_FILE, "w") as f:
                        f.write(good[:len(good) // 2])
                elif spoil == "not the format":
                    with open(bk.SEEN_FILE, "w") as f:
                        json.dump({"oakbox": {}}, f)
                else:
                    os.chmod(bk.SEEN_FILE, 0)
                before = os.stat(bk.SEEN_FILE)
                fakes = [(f"f{i:063x}", now + (i + 1) * 86400, ("hourly",)) for i in range(24)]
                self.arrive([(now + 600, fakes)])
                st = json.loads(rd(bk.SERVE_STATE))
                self.assertIn(bk.SEEN_FILE, st["records_problem"])
                rc, gone, _p = self.prune_at(now + 20 * 86400)
                self.assertEqual((rc, gone), (1, set()))
                self.assertFalse([c for c in self.run.calls if c[0] != "systemctl"])   # restic never ran
                after = os.stat(bk.SEEN_FILE)
                self.assertEqual((after.st_ino, after.st_mtime_ns, after.st_mode),
                                 (before.st_ino, before.st_mtime_ns, before.st_mode))   # never overwritten
                self.assertEqual(self.events.count("backup_records_unusable"), 1)
                with self.assertRaisesRegex(ValueError, "records"):
                    bk.serve_allow("ashbox", run=self.run)
                if spoil != "unreadable" or os.geteuid() != 0:
                    os.chmod(bk.SEEN_FILE, 0o600)
                    if spoil in ("not json", "not the format"):
                        with open(bk.SEEN_FILE, "w") as f:
                            f.write(good)
                    self.assertEqual(bk.serve_refresh(now + 1200)["records_problem"], "")   # usable again

    def test_a_backdated_fake_cannot_take_a_period_that_already_ended(self):
        """A fake may claim up to a day before it arrived and still be counted; it's sorted into periods by when it
        arrived, so it can't become the newest snapshot of a month (or day, week) that ended before it came."""
        now = time.mktime((2030, 12, 1, 10, 0, 0, 0, 0, -1))        # just after November ended
        later = now + 15 * 86400

        def run(fake):
            self.prune_setup()
            batches = self.history(now) + self.history(later, days=15, p="a")[1:]
            if fake:
                batches.append((now, [("f" * 64, now - 10 * 3600 - 60, ("hourly",))]))   # "Nov 30, 23:59"
            self.arrive(batches)
            return self.prune_at(later)
        rc, ref, _ = run(False)
        self.assertEqual(rc, 0)
        self.assertTrue(ref)
        self.tearDown()
        self.setUp()
        rc, gone, p = run(True)
        self.assertEqual((rc, p["odd"]), (0, 1))                   # older than the backup before it: set aside
        self.assertEqual(gone, ref)                                # no real snapshot is lost for it

    def test_a_long_gap_between_looks_doesnt_make_honest_backups_odd(self):
        """The check didn't run for 30 hours (the machine was down): the backups made meanwhile are judged against
        the look before, so they count."""
        self.prune_setup()
        now = time.time()
        hist = self.history(now - 31 * 3600, days=10)
        gap = [(f"c{h:063x}", now - h * 3600, ("hourly",)) for h in range(30, -1, -1)]
        self.arrive(hist + [(now, gap)])
        rc, _gone, p = self.prune_at(now)
        self.assertEqual((rc, p["odd"]), (0, 0))

    def test_restic_never_runs_under_the_lock(self):
        """A prune can take hours: the check, `box backup` and the machine's own backup must not wait for it."""
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now))
        self.run.locked.clear()
        rc, gone, _p = self.prune_at(now)
        self.assertEqual(rc, 0)
        self.assertTrue(gone)
        self.assertEqual(len(self.run.locked), len(self.run.calls))
        self.assertFalse([c for c, held in zip(self.run.calls, self.run.locked) if held])

    def test_untagged_snapshots_are_counted(self):
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now, days=2) + [(now, [("e" * 64, now - 60, ("manual",))])])
        _rc, gone, p = self.prune_at(now)
        self.assertEqual(p["untagged"], 1)
        self.assertNotIn("e" * 64, gone)

    def test_moving_the_folder_the_way_the_message_says(self):
        """box backup serve off, copy the folder (cp -r: root's files), box backup serve --dir NEW: the
        repositories are found there, and every file is the server's again."""
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        bk.serve_deny("oakbox", run=self.run)               # a denied machine's backups count too
        now = time.time()
        self.arrive(self.history(now, days=2))
        new = os.path.join(self.d, "bigger")
        res = bk.admin({"op": "serve", "dir": new}, "ada", self.run)   # not copied there yet: refused
        self.assertIn(f"cp -a {self.dir} {new}", res["error"])
        self.assertIn(f"BACKUP_SERVE_DIR={self.dir}\n", rd(sb.CONF_PATH))
        self.assertTrue(bk.admin({"op": "serve-off"}, "ada", self.run)["ok"])
        res = bk.admin({"op": "serve", "dir": new}, "ada", self.run)   # still refused after serve off
        self.assertIn("To move them", res["error"])
        subprocess.run(["cp", "-r", self.dir, new], check=True)
        chown, ids_ = bk.os.chown, bk.serve_ids
        try:
            bk.os.chown = lambda *a, **k: None
            bk.serve_ids = lambda run=None: (os.getuid() + 1, os.getgid())   # cp -r left them root's
            self.assertTrue(bk.admin({"op": "serve", "dir": new}, "ada", self.run)["ok"])
        finally:
            bk.os.chown, bk.serve_ids = chown, ids_
        self.assertIn(os.path.join(new, "oakbox"), self.owned)
        self.assertEqual(bk.machines()["oakbox"]["repo"], os.path.join(new, "oakbox"))
        st = bk.serve_refresh(now + 600)
        self.assertEqual(st["machines"]["oakbox"]["unreadable"], "")

    def test_files_left_by_a_root_restic_are_given_back(self):
        """restic forget/prune run by hand as root leaves root's 0600 files in a repository; rest-server can't read
        them. Apply, and every keeper prune (before restic and after a prune), give back anything that isn't the server's
        account's."""
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        repo = os.path.join(self.dir, "oakbox")
        os.makedirs(os.path.join(repo, "index"), exist_ok=True)
        deep = os.path.join(repo, "index", "abc")
        open(deep, "w").close()
        me = (os.getuid(), os.getgid())
        self.assertFalse(bk.needs_owning(repo, *me))
        other = next((g for g in os.getgroups() if g != os.getgid()), None)
        if other is None:
            self.skipTest("no second group to give one file")
        os.chown(deep, -1, other)                               # one file deep inside isn't the server's
        self.assertTrue(bk.needs_owning(repo, *me))
        bk.serve_apply(self.run)
        self.assertEqual(self.owned, [repo])
        self.owned.clear()
        now = time.time()
        self.arrive(self.history(now))
        self.prune_at(now)                  # the fake doesn't chown, so: before restic, and again after the prune
        self.assertEqual(self.owned, [repo, repo])

    def test_root_files_are_given_back_before_restic_runs(self):
        """A root restic run by hand leaves files the server's account can't read, so restic run as that account
        fails before it could give them back afterwards: the daily prune and box backup forget give back FIRST."""
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now, days=2))
        repo = os.path.join(self.dir, "oakbox")
        other = next((g for g in os.getgroups() if g != os.getgid()), None)
        if other is None:
            self.skipTest("no second group to give one file")
        os.makedirs(os.path.join(repo, "index"), exist_ok=True)
        open(os.path.join(repo, "index", "abc"), "w").close()
        os.chown(os.path.join(repo, "index", "abc"), -1, other)
        order = []
        bk.own_tree = lambda path, uid, gid: order.append(("own", len(self.run.calls)))
        self.run.rc["snapshots"] = 1                       # restic can't read the repository yet
        self.run.calls.clear()
        bk.serve_prune(self.run, now=now)
        self.assertTrue(order and order[0] == ("own", 0), order)   # before any restic call, even though it failed
        self.run.rc.pop("snapshots")
        order.clear()
        self.run.calls.clear()
        bk.admin({"op": "forget", "name": "oakbox", "ids": ["0" * 8]}, "ada", self.run)
        self.assertEqual(order[0], ("own", 0), order)

    def test_reset_records_is_refused_while_snapshots_are_set_aside(self):
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now, days=2) + [(now, [(f"f{0:063x}", now + 5 * 86400, ("hourly",))])])
        self.prune_at(now)
        with self.assertRaisesRegex(ValueError, "oakbox: 1"):
            bk.reset_records("ada")

    def test_box_backup_forget_removes_snapshots_a_person_chose(self):
        self.prune_setup()
        now = time.time()
        fakes = [(f"f{i:063x}", now + (i + 1) * 86400, ("hourly",)) for i in range(3)]
        self.arrive(self.history(now, days=2) + [(now, fakes)])
        self.prune_at(now)
        self.run.calls.clear()
        self.run.inputs.clear()
        res = bk.admin({"op": "forget", "name": "oakbox", "ids": ["f" + "0" * 7, "f" + "0" * 62 + "1"]}, "ada",
                       self.run)
        self.assertTrue(res["ok"], res)
        restic = [(c, i) for c, i in zip(self.run.calls, self.run.inputs) if c[0] != "systemctl"]
        # only the forget here (seconds): the prune (hours) runs in its own service, so the one-at-a-time admin
        # request path isn't held up
        self.assertEqual([c[1] for c, _i in restic], ["forget"])
        self.assertEqual(restic[0][0][2:], ["--retry-lock", "2m", "f0000000", "f" + "0" * 62 + "1"])
        self.assertIn(["systemctl", "start", "--no-block", bk.PRUNE_SERVICE], self.run.calls)
        self.assertIn("runs now", res["message"])
        pw = json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))["repo_password"]
        self.assertEqual({i for _c, i in restic}, {pw})              # password on stdin, as the server's account
        self.assertEqual(self.events.count("backup_serve_forget"), 1)
        self.assertTrue(json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune_wanted"])
        self.run.calls.clear()                  # that prune: nothing is planned, but the forget wants one
        bk.serve_prune(self.run, now=time.time() + 1)
        self.assertIn("prune", [c[1] for c in self.run.calls if c[0] != "systemctl"])
        self.assertNotIn("prune_wanted", json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"])
        for bad in ([], ["zz"], ["f0"], ["; rm -rf /"]):
            self.assertFalse(bk.admin({"op": "forget", "name": "oakbox", "ids": bad}, "ada", self.run)["ok"], bad)
        self.assertFalse(bk.admin({"op": "forget", "name": "elmbox", "ids": ["f0000000"]}, "ada", self.run)["ok"])

    def test_newest_snapshot_ignores_ones_dated_wrongly(self):
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now, days=2) + [(now + 600, [("f" * 64, now + 9 * 86400, ("hourly",))])])
        self.prune_at(now + 600)
        st = bk.serve_refresh(now + 1200)
        self.assertEqual(st["machines"]["oakbox"]["newest"], int(now))

    def test_missing_records_after_they_were_kept_wait_for_a_person(self):
        """A records file that disappears after records were kept isn't a fresh start (that would take every
        snapshot there, backdated fakes included, at its word) until the owner resets it."""
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now, days=20))
        os.unlink(bk.SEEN_FILE)
        fakes = [(f"b{i:063x}", now - (15 + i) * 86400, ("hourly",)) for i in range(5)]
        self.arrive([(now + 600, fakes)])
        self.assertFalse(os.path.exists(bk.SEEN_FILE))
        self.assertIn("is missing", json.loads(rd(bk.SERVE_STATE))["records_problem"])
        rc, gone, _p = self.prune_at(now + 20 * 86400)
        self.assertEqual((rc, gone), (1, set()))
        self.assertEqual(self.events.count("backup_records_started"), 0)
        res = bk.admin({"op": "reset-records"}, "ada", self.run)
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.events.count("backup_records_reset"), 1)
        st = bk.serve_refresh(now + 1200)
        self.assertEqual(st["records_problem"], "")
        self.assertTrue(all(r["base"] for r in ids().values()))
        # a bad file is set aside, never deleted
        with open(bk.SEEN_FILE, "w") as f:
            f.write("{")
        os.chmod(bk.SEEN_FILE, 0o600)
        res = bk.admin({"op": "reset-records"}, "ada", self.run)
        self.assertIn("set-aside", res["message"])
        aside = [f for f in os.listdir(os.path.dirname(bk.SEEN_FILE)) if ".set-aside-" in f]
        self.assertEqual(len(aside), 1)

    def test_judge_trusts_snapshots_in_arrival_order_never_older_than_the_one_before(self):
        T = 1_900_000_000
        iso = lambda t: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))  # noqa: E731

        def go(rows, since=None):
            """rows: (id, claimed, seen, prev). -> (trusted ids, odd ids)"""
            mine = {i: {"seen": seen, "prev": prev, "base": False} for i, _c, seen, prev in rows}
            trusted, odd = bk.judge([{"id": i, "time": iso(c)} for i, c, _s, _p in rows], mine, since)
            return [x["id"] for x in trusted], [x["id"] for x in odd]
        # a first backup that ran 30 hours, then hourly ones: all count (allowed at T)
        self.assertEqual(go([("a", T + 600, T + 31 * 3600, T), ("b", T + 31 * 3600, T + 32 * 3600, T)], since=T),
                         (["a", "b"], []))
        # dated before the machine was allowed (beyond the clock slack): set aside
        self.assertEqual(go([("a", T - 2 * 3600, T + 600, T)], since=T), ([], ["a"]))
        # older than the newest trusted one before it: set aside, even within a day; then honest ones go on
        rows = [("a", T, T + 600, T), ("b", T - 2 * 3600, T + 1200, T + 600), ("c", T + 3600, T + 4200, T + 1200)]
        self.assertEqual(go(rows, since=T - 60), (["a", "c"], ["b"]))
        # dated later than an hour after it arrived: set aside; exactly an hour: counts
        self.assertEqual(go([("a", T + 3600, T, None), ("b", T + 7200 + 60, T + 3600, T)], since=T - 60),
                         (["a"], ["b"]))
        # no allow time (an old record) and nothing before: a day before the look before it
        self.assertEqual(go([("a", T - 600 - 86400, T, T - 600)]), (["a"], []))
        self.assertEqual(go([("a", T - 600 - 86400 - 3600 - 60, T, T - 600)]), ([], ["a"]))
        mine = {"a": {"seen": T, "prev": None, "base": False}}
        trusted, _odd = bk.judge([{"id": "a", "time": iso(T - 60)}, {"id": "z", "time": iso(T)}], mine, T - 600)
        self.assertEqual([(x["id"], x["slot"]) for x in trusted], [("a", T)])   # z: not noted yet; slot: arrival

    def test_every_keeper_restic_call_gets_the_password_on_stdin(self):
        now = time.time()
        self.prune_setup()
        self.arrive(self.history(now))
        self.prune_at(now)
        pw = json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))["repo_password"]
        restic = [i for i, c in enumerate(self.run.calls) if c[0] != "systemctl"]
        self.assertEqual({self.run.calls[i][1] for i in restic}, {"snapshots", "unlock", "forget", "prune"})
        for i in restic:
            self.assertEqual(self.run.inputs[i], pw)
            self.assertEqual(self.run.raw[i][1:3], ["--password-command", "/usr/bin/cat"])
            self.assertFalse([k for k in self.run.envs[i] if k.startswith("RESTIC_PASSWORD")])

    def test_prune_never_forgets_the_last_14_days_or_untagged_and_waits_for_locks(self):
        now = time.time()
        self.prune_setup()
        hist = self.history(now)
        hist.append((now - 50 * 86400, [("e" * 64, now - 50 * 86400, ("manual",))]))
        self.arrive(hist)
        rc, forgotten, p = self.prune_at(now)
        self.assertEqual(rc, 0)
        seen = {sid: at for at, snaps in hist for sid, _c, _t in snaps}
        self.assertFalse({i for i in forgotten if now - seen[i] < 14 * 86400})        # last 14 days kept
        self.assertNotIn("e" * 64, forgotten)                                         # untagged: kept
        forget = next(c for c in self.run.calls if c[1] == "forget")
        self.assertEqual(forget[2:4], ["--retry-lock", "30m"])
        prune = next(c for c in self.run.calls if c[1] == "prune")
        self.assertIn("--retry-lock", prune)
        self.assertEqual({u for u, c in zip(self.run.users, self.run.calls) if c[0] != "systemctl"}, {bk.SERVE_USER})
        self.assertIn(["try-restart", bk.SERVE_UNIT], self.systemctl())   # the quota is recounted
        st = json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]
        self.assertEqual((p["ok"], p["forgot"]), (True, len(forgotten)))
        self.assertEqual(st["newest"], int(now))

    def test_plan_keeps_the_oldest_until_a_rule_has_all_its_periods_and_ties_by_arrival(self):
        """Like restic: while a machine has fewer than 3 months, the monthly rule keeps its oldest snapshot. And
        snapshots that arrived in the same check as a kept one are kept with it."""
        now = time.mktime((2030, 6, 30, 12, 0, 0, 0, 0, -1))
        trusted = [{"id": f"{h:064x}", "claimed": now - h * 3600, "seen": now - h * 3600, "slot": now - h * 3600,
                    "hostname": "oakbox", "tags": ["hourly"]} for h in range(24 * 40)]
        oldest = trusted[-1]["id"]
        self.assertNotIn(oldest, bk.plan_forget(trusted, now, 0))
        twin = dict(trusted[0], id="e" * 64, claimed=trusted[0]["claimed"] - 60)   # same check as the newest
        self.assertNotIn("e" * 64, bk.plan_forget(trusted + [twin], now + 60, 0))

    def test_newest_only_keeps_one_and_a_good_one_when_the_newest_shrank(self):
        now = time.time()

        def snap(i, days_ago, files, host="oakbox", tags=("hourly",)):
            t = now - days_ago * 86400
            return {"id": f"{i:064x}", "claimed": t, "seen": t, "slot": t, "hostname": host, "tags": list(tags),
                    "summary": {"total_files_processed": files} if files is not None else None}

        def left(*snaps):
            gone = set(bk.plan_forget(list(snaps), now, 14, newest=True))
            return [int(s["id"], 16) for s in snaps if s["id"] not in gone]
        self.assertEqual(left(snap(1, 0, 1000), snap(2, 1, 1100), snap(3, 9, 900)), [1])
        self.assertEqual(left(snap(1, 0, 10), snap(2, 1, 20), snap(3, 2, 1000), snap(4, 3, 1000)), [1, 3])     # emptied: the last good one stays
        self.assertEqual(left(snap(1, 0, 10), snap(2, 40, 1000)), [1])                                       # small for a month: that is its size now
        self.assertEqual(left(snap(1, 0, None), snap(2, 1, None)), [1])                                      # an older restic says no number
        self.assertEqual(left(snap(1, 1, 5), snap(2, 2, 5), snap(3, 0, 5, "elmbox"), snap(4, 9, 5, tags=("manual",))), [1, 3, 4])
        self.assertEqual([bk.keeps_newest({"BACKUP_KEEP": v}) for v in ("newest", "Newest ", "", "history", "nwest")], [True, True, False, False, False])

    @unittest.skipUnless(shutil.which("restic"), "needs restic")
    def test_newest_only_in_this_machines_own_repository(self):
        with tempfile.TemporaryDirectory() as d:
            env = dict(os.environ, RESTIC_REPOSITORY=d + "/repo", RESTIC_PASSWORD="test-only", RESTIC_CACHE_DIR=d + "/cache")
            data = os.path.join(d, "data")
            os.makedirs(data)

            def restic(*cmd):
                return subprocess.run(["restic", *cmd], env=env, check=True, capture_output=True, text=True).stdout
            restic("init")
            for i in range(3):
                with open(os.path.join(data, f"f{i}"), "w") as f:
                    f.write("x")
                restic("backup", "--tag", "hourly", "--host", "oakbox", data, *([d + "/repo/config"] if i == 2 else []))   # a folder was added
            old, why = bk.own_old("restic", env)
            ids = [s["id"] for s in json.loads(restic("snapshots", "--json"))]
            self.assertEqual((sorted(old), why), (sorted(ids[:2]), ""))
            self.assertTrue(bk.own_old("restic", dict(env, RESTIC_PASSWORD="wrong"))[1])

    def test_plan_keeps_the_policy_by_claimed_time(self):
        now = time.mktime((2030, 6, 30, 12, 0, 0, 0, 0, -1))
        trusted = [{"id": f"{h:064x}", "claimed": now - h * 3600, "seen": now - h * 3600, "slot": now - h * 3600,
                    "hostname": "oakbox",
                    "tags": ["hourly"]} for h in range(24 * 200)]
        kept = len(trusted) - len(bk.plan_forget(trusted, now, 0))
        self.assertTrue(30 <= kept <= 24 + 7 + 4 + 3, kept)       # buckets overlap: at most 38, at least 30

    def test_prune_failure_is_reported_once_even_without_stderr(self):
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now))
        self.run.rc["forget"] = 1
        self.assertEqual(bk.serve_prune(self.run, now=now), 1)
        self.assertIn("failed", json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]["error"])
        self.run.rc["forget"], self.run.rc["prune"] = 0, 1   # forgotten, but the prune failed: nothing counted
        self.run.calls.clear()
        self.assertEqual(bk.serve_prune(self.run, now=now), 1)
        p = json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]
        self.assertEqual(p["forgot"], 0)
        self.assertNotIn(["try-restart", bk.SERVE_UNIT], self.systemctl())
        self.run.rc["prune"] = 0
        bk.serve_prune(self.run, now=now)
        self.assertEqual(self.events.count("backup_prune_failed"), 1)
        self.assertEqual(json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]["failing"], 0)
        self.run.rc["snapshots"] = 1                        # can't even list: no forget at all
        self.run.calls.clear()
        self.assertEqual(bk.serve_prune(self.run, now=now), 1)
        self.assertNotIn("forget", self.run.verbs())

    def test_a_machines_own_long_backup_holding_its_copy_isnt_a_failed_cleanup(self):
        """A machine's backup ran for hours and held its copy past the prune's lock wait: the cleanup failed the unit
        (a crash record) although it only had to come back the next day. It is noted, the unit succeeds, and the
        warning after PRUNE_FAILING_S still counts from that day."""
        self.prune_setup()
        now = time.time()
        self.arrive(self.history(now))
        self.run.rc["forget"], self.run.err["forget"] = 11, "unable to create lock in backend: repository is already locked"
        self.assertEqual(bk.serve_prune(self.run, now=now), 0)
        p = json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]
        self.assertTrue(p["locked"] and "own backup" in p["error"] and p["failing"] == int(now))
        self.assertNotIn("backup_prune_failed", self.events)
        self.run.rc["forget"], self.run.err["forget"] = 1, "something else"   # any other error still fails it
        self.assertEqual(bk.serve_prune(self.run, now=now + 86400), 1)
        self.assertEqual(json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]["failing"], int(now))

    def test_admin_requests(self):
        self.conf(BACKUP_SERVE_DIR="")
        self.assertFalse(bk.admin({"op": "serve"}, "ada", self.run)["ok"])
        res = bk.admin({"op": "serve", "dir": self.dir, "port": 9000}, "ada", self.run)
        self.assertTrue(res["ok"], res)
        self.assertIn("BACKUP_SERVE_PORT=9000", rd(sb.CONF_PATH))
        self.assertFalse(bk.admin({"op": "serve", "port": 80}, "ada", self.run)["ok"])
        self.assertTrue(bk.admin({"op": "allow", "name": "oakbox"}, "ada", self.run)["ok"])
        self.assertFalse(bk.admin({"op": "allow", "name": "../etc"}, "ada", self.run)["ok"])
        self.assertTrue(bk.admin({"op": "key", "name": "oakbox"}, "ada", self.run)["key"].endswith("="))
        other = os.path.join(self.d, "elsewhere")
        res = bk.admin({"op": "serve", "dir": other}, "ada", self.run)     # repositories are in the old folder
        self.assertIn("To move them", res["error"])
        self.assertIn(f"BACKUP_SERVE_DIR={self.dir}\n", rd(sb.CONF_PATH))
        st = bk.admin({"op": "status"}, "ada", self.run)
        self.assertEqual([m["name"] for m in st["serving"]["machines"]], ["oakbox"])
        self.assertNotIn("password", json.dumps(st))            # status never carries a secret
        self.assertNotIn("password", rd(bk.SERVE_STATE))        # nor the world-readable notes
        self.assertTrue(bk.admin({"op": "serve-off"}, "ada", self.run)["ok"])
        self.assertIn("BACKUP_SERVE_DIR=\n", rd(sb.CONF_PATH))
        self.assertFalse(bk.admin({"op": "nope"}, "ada", self.run)["ok"])


class ServeFolderTakeover(Base):
    def test_only_a_new_empty_or_own_folder_and_repositories_get_one_owner(self):
        d = os.path.join(self.d, "machines")
        os.makedirs(d)
        open(os.path.join(d, "photo.jpg"), "w").close()
        self.conf(BACKUP_SERVE_DIR=d)
        with self.assertRaisesRegex(ValueError, "already holds other files"):
            bk.serve_apply(self.run)
        os.unlink(os.path.join(d, "photo.jpg"))
        bk.serve_apply(self.run)                            # empty: taken, and marked
        bk.serve_allow("oakbox", run=self.run)
        bk.serve_apply(self.run)                            # ours now, with a repository in it: fine
        self.assertEqual(self.owned, [])                    # already the server's: nothing walked
        # copied in by root (cp -r), or written by root before: every file is given to the server's account
        chown, ids_ = bk.os.chown, bk.serve_ids
        try:
            bk.os.chown = lambda *a, **k: None
            bk.serve_ids = lambda run=None: (os.getuid() + 1, os.getgid())
            bk.serve_apply(self.run)
        finally:
            bk.os.chown, bk.serve_ids = chown, ids_
        self.assertEqual(self.owned, [os.path.join(d, "oakbox")])

    def test_serve_dir_is_checked_before_it_is_saved(self):
        d = os.path.join(self.d, "machines")
        os.makedirs(d)
        open(os.path.join(d, "photo.jpg"), "w").close()
        res = bk.admin({"op": "serve", "dir": d}, "ada", self.run)
        self.assertIn("already holds other files", res["error"])
        self.assertNotIn("BACKUP_SERVE_DIR", rd(sb.CONF_PATH))

    def test_own_backups_never_go_inside_the_served_folder(self):
        served = os.path.join(self.d, "drive", "machines")
        self.conf(BACKUP_SERVE_DIR=served)
        for repo in (served, os.path.join(served, "own"), os.path.join(self.d, "drive")):
            self.assertEqual(bk.cmd_run(type("A", (), {"prune": False})(),
                                        {"BACKUP_DIR": repo, "BACKUP_SERVE_DIR": served}, run=self.run), 1, repo)
            self.assertIn("inside each other", json.loads(rd(bk.STATE))["error"])
        self.assertFalse([c for c in self.run.calls if c[0] != "systemctl"])

    def test_quota_growth_keeps_room_for_local_backups_and_the_drive_reserve(self):
        g = 1 << 30
        self.assertEqual(bk.grow_limit(450*g, 450*g, 400*g, 1000*g), 600*g)
        self.assertEqual(bk.grow_limit(450*g, 450*g, 100*g, 1000*g), 450*g)
        self.assertEqual(bk.grow_limit(450*g, 200*g, 700*g, 1000*g), 450*g)

    def test_quota_is_90_percent_of_the_smaller_of_half_the_drive_and_free(self):
        class V:
            f_frsize, f_blocks = 1, 1000 << 30
        saved = bk.os.statvfs
        try:
            for free, want in ((800 << 30, int((500 << 30) * 0.9)), (100 << 30, int((100 << 30) * 0.9))):
                V.f_bavail = free
                bk.os.statvfs = lambda d: V
                self.assertEqual(bk.serve_max_bytes("/m", cfg={}, st={}), want)
        finally:
            bk.os.statvfs = saved

    def test_refuses_a_folder_inside_around_or_equal_to_its_own_backups(self):
        bk.check_serve_dir = self.saved["check_serve_dir"]
        own = "/mnt/drive/restic"
        self.conf(BACKUP_DIR=own)
        for d in (own, own + "/machines", "/mnt/drive"):
            with self.assertRaisesRegex(ValueError, "inside each other", msg=d):
                bk.check_serve_dir(d)
        for d in ("/", ""):                                 # a clear answer, before any overlap is worked out
            with self.assertRaisesRegex(ValueError, "^/ can't hold backups", msg=d):
                bk.check_serve_dir(d)
        res = bk.admin({"op": "serve", "dir": "/"}, "ada", self.run)
        self.assertIn("/ can't hold backups", res["error"])


class KeeperRestic(unittest.TestCase):
    """The keeper's exact restic command line, and that restic really takes the password that way."""

    def test_exact_command_line(self):
        got = {}

        def run(cmd, env=None, input=None, **kw):
            got.update(cmd=cmd, env=env, input=input)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        saved = bk.shutil.which, bk.serve_ids
        bk.shutil.which = lambda x: "/usr/bin/restic"
        bk.serve_ids = lambda run=None: (991, 990)          # sbbackup's uid and its primary group
        try:
            bk.serve_restic({"repo": "/mnt/b/machines/oakbox", "repo_password": "pw-abc"}, ["init"], run, cache=False)
        finally:
            bk.shutil.which, bk.serve_ids = saved
        self.assertEqual(got["cmd"], ["setpriv", "--reuid", "991", "--regid", "990", "--clear-groups", "--",
                                      "/usr/bin/restic", "--password-command", "/usr/bin/cat", "--no-cache", "init"])
        self.assertEqual(got["input"], "pw-abc")
        self.assertEqual(got["env"]["RESTIC_REPOSITORY"], "/mnt/b/machines/oakbox")
        self.assertFalse([k for k in got["env"] if k.startswith("RESTIC_PASSWORD")])

    @unittest.skipUnless(bk.shutil.which("restic") and os.path.exists(bk.PASSWORD_COMMAND), "restic isn't installed")
    def test_real_restic_takes_the_password_this_way(self):
        """Without setpriv (no root here), the same argv and stdin: init, list, and a wrong password refused."""
        d = tempfile.mkdtemp()
        saved = (bk.as_serve_user, bk.SERVE_CACHE)
        bk.as_serve_user = lambda cmd: list(cmd)
        bk.SERVE_CACHE = os.path.join(d, "cache")
        try:
            rec = {"repo": os.path.join(d, "repo"), "repo_password": "x" * 40}
            _r, err = bk.serve_restic(rec, ["init"], cache=False, timeout=120)
            self.assertEqual(err, "")
            r, err = bk.serve_restic(rec, ["snapshots", "--json", "--no-lock"], timeout=120)
            self.assertEqual((err, json.loads(r.stdout)), ("", []))
            _r, err = bk.serve_restic(dict(rec, repo_password="y" * 40), ["snapshots", "--json"], timeout=120)
            self.assertTrue(err)
            self.assertNotIn("y" * 40, err)
        finally:
            bk.as_serve_user, bk.SERVE_CACHE = saved

    @unittest.skipUnless(bk.shutil.which("restic") and os.path.exists(bk.PASSWORD_COMMAND), "restic isn't installed")
    def test_a_backup_that_was_cut_off_does_not_stop_the_cleanup(self):
        """Real restic: a killed backup's lock refuses every forget until it is unlocked, and the cleanup does that itself."""
        d = tempfile.mkdtemp()
        self.addCleanup(bk.shutil.rmtree, d, True)
        rec = {"repo": os.path.join(d, "repo"), "repo_password": "x" * 40}
        env = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
        env.update(RESTIC_REPOSITORY=rec["repo"], RESTIC_PASSWORD="x" * 40, RESTIC_CACHE_DIR=os.path.join(d, "cache"))
        with mock.patch.object(bk, "as_serve_user", list), mock.patch.object(bk, "SERVE_CACHE", os.path.join(d, "cache")):
            self.assertEqual(bk.serve_restic(rec, ["init"], timeout=120)[1], "")
            for i in range(2):
                subprocess.run(["restic", "backup", "--quiet", "--stdin"], input=str(i), text=True, env=env, check=True, timeout=120)
            ids = [x["id"] for x in bk.list_snapshots(rec, subprocess.run)[0]]
            p = subprocess.Popen(["restic", "backup", "--quiet", "--stdin"], stdin=subprocess.PIPE, env=env)
            try:
                # A temporary file appears here before restic publishes the lock under its content ID.
                # Killing it at that point leaves nothing for prune to refuse.
                locks = os.path.join(rec["repo"], "locks")
                until = time.monotonic() + 60
                while not any(re.fullmatch(r"[0-9a-f]{64}", name) for name in os.listdir(locks)):
                    self.assertIsNone(p.poll(), "backup exited before taking its lock")
                    self.assertLess(time.monotonic(), until, "restic never published its lock")
                    time.sleep(0.1)
            finally:
                p.kill()
                p.wait()
                p.stdin.close()
            self.assertIn("lock", bk.serve_restic(rec, ["prune"], timeout=120)[1])
            with mock.patch.object(bk, "give_back", lambda *a: ""), mock.patch.object(bk, "plan_forget", lambda *a: [ids[0]]), \
                    mock.patch.object(bk, "drop_records", lambda *a: ""), mock.patch.object(bk, "RETRY_LOCK", []):
                res, _did = bk.prune_one("oakbox", rec, {}, subprocess.run, time.time())
            self.assertEqual(res["error"], "")
            self.assertEqual([x["id"] for x in bk.list_snapshots(rec, subprocess.run)[0]], [ids[1]])


class ServeFolderAndUnits(unittest.TestCase):
    def test_refuses_homes_temp_etc_and_the_system_drive(self):
        for d in ("/home/ada/b", "/root/b", "/tmp/b", "/", "relative", "/mnt/a b", "/etc/x", "/var/lib/sharedbox/x"):
            with self.assertRaises(ValueError, msg=d):
                bk.check_serve_dir(d)
        with self.assertRaisesRegex(ValueError, "system drive"):
            bk.check_serve_dir("/var/lib/not-a-second-drive")

    def test_server_is_append_only_capped_and_its_own_unprivileged_account(self):
        unit = rd(os.path.join(ROOT, "systemd", "sharedbox-backup-serve.service"))
        start = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
        for flag in ("--append-only", "--private-repos", "--listen ${BACKUP_SERVE_LISTEN}",
                     "--max-size ${BACKUP_SERVE_MAX_BYTES}", f"--htpasswd-file {bk.SERVE_LIB}/htpasswd"):
            self.assertIn(flag, start)
        self.assertNotIn("--no-auth", start)
        self.assertIn(f"User={bk.SERVE_USER}\n", unit)
        self.assertNotIn("User=root", unit)
        inacc = next(ln for ln in unit.splitlines() if ln.startswith("InaccessiblePaths="))
        for p in ("/etc/shadow", "/etc/gshadow", "/etc/sharedbox", "/root"):
            self.assertIn(p, inacc)
        for line in ("CapabilityBoundingSet=\n", "ProtectSystem=strict", "NoNewPrivileges=yes", "ExecReload="):
            self.assertIn(line, unit)

    def test_prune_service_is_sandboxed(self):
        unit = rd(os.path.join(ROOT, "systemd", "sharedbox-backup-prune.service"))
        for line in ("ProtectSystem=strict", "NoNewPrivileges=yes", "ProtectHome=yes", "PrivateTmp=yes",
                     "CapabilityBoundingSet=CAP_SETUID CAP_SETGID CAP_DAC_READ_SEARCH",
                     "ReadWritePaths=-/var/cache/restic-serve /var/lib/sharedbox"):
            self.assertIn(line, unit)

    def test_arrival_check_runs_every_10_minutes_on_its_own(self):
        timer = rd(os.path.join(ROOT, "systemd", "sharedbox-backup-check.timer"))
        unit = rd(os.path.join(ROOT, "systemd", "sharedbox-backup-check.service"))
        self.assertIn("OnCalendar=*:0/10", timer)
        self.assertIn("ExecStart=/usr/lib/sharedbox/sharedbox-backup serve check", unit)
        for line in ("ProtectSystem=strict", "ReadWritePaths=/var/lib/sharedbox -/etc/sharedbox/backup-serve",
                     "CapabilityBoundingSet=CAP_DAC_READ_SEARCH", "RestrictAddressFamilies=AF_UNIX"):
            self.assertIn(line, unit)
        self.assertIn("sharedbox-backup-check.timer", rd(os.path.join(ROOT, "install.sh")))

class ServeTune(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.saved = (tune.BACKUP_SERVE_STATE, sb.CONF_PATH)
        tune.BACKUP_SERVE_STATE = os.path.join(self.d, "backup-serve.json")
        sb.CONF_PATH = os.path.join(self.d, "sharedbox.conf")
        with open(sb.CONF_PATH, "w") as f:
            f.write("BACKUP_SERVE_DIR=/mnt/b/machines\n")

    def tearDown(self):
        tune.BACKUP_SERVE_STATE, sb.CONF_PATH = self.saved

    def state(self, **kw):
        with open(tune.BACKUP_SERVE_STATE, "w") as f:
            json.dump(kw, f)

    def test_server_state_stale_machines_prune_and_future_snapshots_and_address_change(self):
        now = time.time()
        self.state(listen="100.64.0.2:8484", machines={
            "oakbox": {"allowed": True, "newest": now - 600, "prune": {"ok": True}},
            "ashbox": {"allowed": True, "newest": now - 3 * 86400, "prune": {"ok": False, "error": "locked"}},
            "elmbox": {"allowed": True, "newest": now - 60, "prune": {"ok": True, "odd": 3,
                                                                     "warning": "3 snapshot(s) dated far from"}},
            "ashtree": {"allowed": True, "newest": now - 60, "unreadable": "the backup folder isn't there",
                        "prune": {"ok": False, "error": "the backup folder isn't there"}},
            "oldbox": {"allowed": False, "newest": now - 90 * 86400}})
        r = {f["name"]: f for f in tune.check_backup_serve(now, active=True, ip="100.64.0.2")}
        self.assertTrue(r["backup server"]["ok"])
        self.assertTrue(r["newest backup of oakbox"]["ok"])
        self.assertFalse(r["newest backup of ashbox"]["ok"])
        self.assertIn("prune failing", r["pruning of ashbox"]["now"])
        self.assertIn("dated far from", r["backups of elmbox"]["now"])
        self.assertIn("isn't there", r["backup folder of ashtree"]["now"])
        self.assertNotIn("newest backup of oldbox", r)               # not allowed any more: no warning
        self.assertNotIn("backup server address", r)
        r = {f["name"]: f for f in tune.check_backup_serve(now, active=False, ip="100.64.0.7")}
        self.assertFalse(r["backup server"]["ok"])
        self.assertIn("box backup serve", r["backup server address"]["why"])

    def test_records_problem_stale_check_and_untagged(self):
        now = time.time()
        self.state(listen="", checked=now - 2 * 3600, records_problem="/x/seen.json isn't valid", machines={
            "oakbox": {"allowed": True, "newest": now - 600, "prune": {"ok": True, "untagged": 2}}})
        r = {f["name"]: f for f in tune.check_backup_serve(now, active=True, ip="")}
        self.assertIn("isn't valid", r["backup arrival records"]["now"])
        self.assertFalse(r["backup arrival check"]["ok"])
        self.assertIn("2 snapshot(s) without the hourly tag", r["untagged backups of oakbox"]["now"])
        self.state(listen="", checked=now - 600, machines={"oakbox": {"allowed": True, "newest": now - 600,
                                                                      "prune": {"ok": True}}})
        r = {f["name"]: f for f in tune.check_backup_serve(now, active=True, ip="")}
        self.assertFalse({"backup arrival records", "backup arrival check", "untagged backups of oakbox"} & set(r))

    def test_quota_and_drive_warn_above_80_percent(self):
        self.state(listen="", used_bytes=85 * 10**9, max_bytes=100 * 10**9, disk_used_pct=50.0)
        r = {f["name"]: f for f in tune.check_backup_serve(time.time(), active=True, ip="")}
        self.assertFalse(r["backup server quota"]["ok"])
        self.assertTrue(r["backup drive"]["ok"])
        self.state(listen="", used_bytes=10 * 10**9, max_bytes=100 * 10**9, disk_used_pct=91.0)
        r = {f["name"]: f for f in tune.check_backup_serve(time.time(), active=True, ip="")}
        self.assertTrue(r["backup server quota"]["ok"])
        self.assertFalse(r["backup drive"]["ok"])

    def test_nothing_when_not_serving(self):
        with open(sb.CONF_PATH, "w") as f:
            f.write("BACKUP_SERVE_DIR=\n")
        self.assertEqual(tune.check_backup_serve(active=True, ip="100.64.0.2"), [])


class BoxKey(unittest.TestCase):
    def test_key_never_goes_to_a_terminal_and_to_fetches_it_itself(self):
        src = sbtestenv.box_source()
        body = src[src.index("def cmd_backup("):src.index("def backup_status_text(")]
        self.assertIn("if not a.raw or sys.stdout.isatty():", body)
        self.assertIn('"ssh", "-o", "BatchMode=yes"', body)
        self.assertIn('"--raw"', body)
        self.assertNotIn("sys.stdin", body)                       # the key is never read from a person or a paste
        self.assertNotIn("print(key", body)
        self.assertIn('wipe=op == "key"', body)                   # the reply holding the key is emptied once read
        ar = src[src.index("def admin_request("):src.index("# ---------- issues")]
        self.assertIn('open(reply, "w").close()', ar)

    def test_status_shows_odd_and_untagged_counts_and_the_odd_ids(self):
        src = sbtestenv.box_source()
        body = src[src.index("def backup_status_text("):src.index("def cmd_reboot(")]
        ns = {"fmt_ts": lambda t: "then"}
        exec(body, ns)
        text = ns["backup_status_text"]({"on": False, "serving": {"dir": "/m", "machines": [
            {"name": "oakbox", "allowed": True, "last": 1, "prune": {"odd": 2, "untagged": 1,
                                                                    "odd_ids": ["a" * 64, "b" * 64]}}]}})
        self.assertIn("2 dated wrongly, 1 without the hourly tag", text)
        self.assertIn("aaaaaaaa bbbbbbbb", text)
        self.assertIn("box backup forget", rd(os.path.join(LIB, "sharedbox-tune")))

    def test_source_says_how_to_recover_from_a_keeper_address_change(self):
        self.assertIn("if its address changed: box backup to", rd(os.path.join(LIB, "sharedbox-backup")))


class RestServerRelease(unittest.TestCase):
    def test_picks_the_linux_build_and_its_checksum(self):
        tools = load("sbtools_backup", os.path.join(LIB, "sharedbox-tools"))
        rel = {"tag_name": "v0.15.0", "assets": [
            {"name": "rest-server_0.15.0_linux_amd64.tar.gz", "browser_download_url": "https://example.net/a.tgz"},
            {"name": "rest-server_0.15.0_linux_arm64.tar.gz", "browser_download_url": "https://example.net/b.tgz"}]}
        sums = "1" * 64 + "  rest-server_0.15.0_linux_arm64.tar.gz\n" + "a" * 64 + \
            "  rest-server_0.15.0_linux_amd64.tar.gz\n"
        self.assertEqual(tools.rest_server_pick(rel, sums, "amd64"), ("0.15.0", "https://example.net/a.tgz", "a" * 64))
        with self.assertRaises(RuntimeError):
            tools.rest_server_pick(rel, sums, "armv7")
        with self.assertRaises(RuntimeError):
            tools.rest_server_pick(dict(rel, tag_name="v1;rm"), sums, "amd64")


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

    def test_off_or_waiting_is_nothing_to_report(self):
        for conf in ("BACKUP_DIR=\n", "BACKUP_AUTO=off\n", "BACKUP_AUTO=on\n"):
            self.conf(conf)
            self.assertEqual(tune.check_backup(), [], conf)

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

    def test_another_machine_is_named(self):
        self.conf("BACKUP_DIR=rest:http://100.64.0.2:8484/oakbox/\nBOXES=birchbox=100.64.0.2\n")
        r = tune.check_backup()[0]
        self.assertIn("birchbox", r["want"] if "want" in r else json.dumps(r))
        self.assertIn("another machine", json.dumps(r))



class RepoWalk(unittest.TestCase):
    """Root walks repositories inside a folder the server's account owns: it must never follow a link out."""
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d, True)
        self.outside = os.path.join(self.d, "etc")
        os.makedirs(self.outside)
        open(os.path.join(self.outside, "shadow"), "w").close()
        self.repo = os.path.join(self.d, "machines", "oakbox")
        os.makedirs(os.path.join(self.repo, "data"))
        open(os.path.join(self.repo, "data", "ab"), "w").close()

    def seen(self, path):
        out = []
        bk.walk_repo(path, lambda info, _chown: out.append(info.st_ino) and False)
        return out

    def test_a_repository_swapped_for_a_link_is_refused(self):
        shutil.rmtree(self.repo)
        os.symlink(self.outside, self.repo)
        with self.assertRaisesRegex(ValueError, "isn't a plain folder"):
            bk.needs_owning(self.repo, os.getuid(), os.getgid())
        self.assertIn("isn't a plain folder", self._give_back())   # the prune reports it rather than walking

    def _give_back(self):
        saved = bk.serve_ids
        bk.serve_ids = lambda run=None: (os.getuid(), os.getgid())
        try:
            return bk.give_back({"repo": self.repo})
        finally:
            bk.serve_ids = saved

    def test_links_inside_are_never_followed(self):
        os.symlink(self.outside, os.path.join(self.repo, "data", "evil"))
        os.symlink(os.path.join(self.outside, "shadow"), os.path.join(self.repo, "keys"))
        shadow = os.stat(os.path.join(self.outside, "shadow")).st_ino
        inos = self.seen(self.repo)
        self.assertNotIn(shadow, inos)
        self.assertNotIn(os.stat(self.outside).st_ino, inos)
        self.assertEqual(len(inos), 5)   # the folder, data, data/ab and the two links themselves

    def test_a_missing_repository_is_nothing_to_do(self):
        self.assertFalse(bk.needs_owning(os.path.join(self.d, "nope"), 0, 0))


class KeeperSecretsStayLocal(unittest.TestCase):
    def test_kept_machines_sign_ins_only_go_into_a_local_backup(self):
        self.assertNotIn(bk.SERVE_ETC, bk.excludes("/mnt/backup/repo"))
        self.assertIn(bk.SERVE_ETC, bk.excludes("rest:http://100.64.0.2:8484/birchbox/"))
        self.assertIn(bk.SERVE_ETC, bk.excludes("sftp:alice@example.net:/b"))
        for name in ("build", "dist", "target"):          # those names are often source
            self.assertNotIn(name, bk.EXCLUDES)


class RestServerLine(unittest.TestCase):
    def test_follows_one_line_and_waits_three_days(self):
        tools = load("sbtools_backup_line", os.path.join(LIB, "sharedbox-tools"))
        now = time.mktime(time.strptime("2026-06-10", "%Y-%m-%d"))
        rels = [{"tag_name": "v1.0.0", "published_at": "2026-01-01T00:00:00Z"},
                {"tag_name": "v0.15.3", "published_at": "2026-06-09T00:00:00Z"},           # too new
                {"tag_name": "v0.15.2", "published_at": "2026-05-01T00:00:00Z", "prerelease": True},
                {"tag_name": "v0.15.1", "published_at": "2026-04-01T00:00:00Z"},
                {"tag_name": "v0.15.0", "published_at": "2026-03-01T00:00:00Z"},
                {"tag_name": "v0.14.9", "published_at": "2026-05-01T00:00:00Z"}]
        self.assertEqual(tools.rest_server_choose(rels, now, line="0.15")["tag_name"], "v0.15.1")
        self.assertIsNone(tools.rest_server_choose(rels, now, line="0.16"))
        self.assertIsNone(tools.rest_server_choose({"message": "rate limited"}, now))


class ForgetRequestSize(unittest.TestCase):
    def test_a_forget_with_1000_ids_fits_the_admin_request_limit(self):
        admin = sbtestenv.load_admin()
        raw = json.dumps({"action": "backup", "op": "forget", "name": "oakbox", "ids": ["a" * 64] * 1000})
        self.assertLessEqual(len(raw), admin.BACKUP_REQ_MAX)
        self.assertLess(admin.BACKUP_REQ_MAX, 4 * sb.SKILL_MAX_BYTES)   # still inside what the drop reader reads


class BackupAlert(unittest.TestCase):
    def test_keeper_warns_before_its_limit_stops_backups(self):
        health = load("sbhealth_keeper", os.path.join(LIB, "sharedbox-health"))
        with tempfile.TemporaryDirectory() as d, unittest.mock.patch.object(sb, "STATE_DIR", d):
            for used, expected in ((79, []), (80, ["yellow"]), (95, ["red"])):
                sb.write_json(os.path.join(d, "backup-serve.json"), {"on": True, "used_bytes": used, "max_bytes": 100})
                self.assertEqual([level for level, _ in health.cleanup_problems()], expected)

    def test_failing_backups_raise_a_red_alert_with_a_stable_text(self):
        health = load("sbhealth_backup", os.path.join(LIB, "sharedbox-health"))
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        saved = sb.STATE_DIR
        sb.STATE_DIR = d
        self.addCleanup(setattr, sb, "STATE_DIR", saved)
        now = 1_000_000

        def state(**kw):
            with open(os.path.join(d, "backup.json"), "w") as f:
                json.dump(kw, f)
            return health.backup_problems({"BACKUP_DIR": "/mnt/b"}, now)
        self.assertEqual(state(last_ok=now - 600, last_try=now - 600, error=""), [])
        self.assertEqual(state(last_ok=now - 2 * 3600, last_try=now - 60, error="the drive isn't mounted"), [])
        a = state(last_ok=now - 4 * 3600, last_try=now - 60, error="the drive isn't mounted")
        b = state(last_ok=now - 9 * 3600, last_try=now - 60, error="restic failed (1)")
        self.assertEqual(a, b)
        self.assertEqual(a[0][0], "red")
        self.assertEqual(state(last_try=now - 60, error="restic init failed")[0][0], "red")   # never worked
        # only the keeper's lock (its prune runs up to 6 h): no alert until a prune can't still be running
        locked = dict(last_try=now - 60, error="restic backup failed (11): repository is already locked")
        self.assertEqual(state(last_ok=now - 5 * 3600, locked_since=now - 4 * 3600, **locked), [])
        self.assertEqual(state(locked_since=now - 3600, **locked), [])
        self.assertEqual(state(last_ok=now - 8 * 3600, locked_since=now - 3600, **locked)[0][0], "red")
        self.assertEqual(health.backup_problems({"BACKUP_DIR": ""}, now), [])
        # a day without one is an emergency whatever the reason, once a machine that was off has had time to catch up
        old = state(last_ok=now - 25 * 3600, last_try=now - 25 * 3600, error="")
        self.assertRegex(old[0][1], sb.EMERGENCY_RE)
        self.assertEqual(health.backup_problems({"BACKUP_DIR": "/mnt/b"}, now, up_days=0.01), [])
        # the first backup to a new place sends everything: no alert while it runs, for a day; a failed one still is
        place = {"repo": "/mnt/b", "to": "/mnt/b", "since": now - 3600}
        for running, first, error, alerts in ((True, place, "", 0), (False, place, "", 1), (True, place, "no room", 1),
                                              (True, dict(place, since=now - 25 * 3600), "", 1),
                                              (True, dict(place, repo="/mnt/c"), "", 1), (True, None, "", 1)):
            health.backup_running = lambda running=running: running
            got = state(last_ok=now - 50 * 3600, last_try=now - 50 * 3600, error=error, first=first)
            self.assertEqual(len(got), alerts, (running, first, error))
        first = state(last_ok=now - 8 * 3600, last_try=now, error="x")   # the same problem all along, for its agent
        self.assertEqual(*[sbproblems.classify(p[0][1], "birchbox", "ada") for p in (first, old)])
        bad = state(last_ok=now - 60, last_try=now - 60, error="", repo="/mnt/b", test={"repo": "/mnt/b", "ok": False})
        self.assertRegex(bad[0][1], sb.EMERGENCY_RE)
        self.assertEqual(sbproblems.classify(bad[0][1], "birchbox", "ada")["kind"], "backup-test")
        self.assertEqual(state(last_ok=now - 60, last_try=now - 60, error="", repo="/mnt/c",
                               test={"repo": "/mnt/b", "ok": False}), [])   # of a place no longer used
        for off in ({"BACKUP_DIR": "", "BACKUP_AUTO": "off"}, {"BACKUP_DIR": "", "BACKUP_AUTO": "on"}):
            self.assertEqual(health.backup_problems(off, now), [])


if __name__ == "__main__":
    unittest.main()
