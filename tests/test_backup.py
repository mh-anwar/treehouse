"""Backups (lib/sharedbox-backup): to a second drive (off without BACKUP_DIR, refuses the system drive, makes the
repository and its password once, never overwrites a password or another folder, keeps partial snapshots, prunes
once a day, takes over a hand-made restic setup), to another machine (rest: with root-only credentials, never
pruned from the source; sftp:), keeping other machines' backups (`box backup serve`: append-only rest-server on the
Tailscale address, a repository and sign-in per machine, --reuse, daily prune there), and the `box tune` check.
A fake restic, systemctl and rest-server; no root, no disks, no network.
    python3 -m unittest tests.test_backup -v"""

import base64
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import re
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


class Fake:
    """restic and systemctl: records every call (setpriv's prefix noted and stripped) with the environment it got."""

    def __init__(self):
        self.calls, self.envs, self.users, self.inputs, self.rc, self.err, self.out = [], [], [], [], {}, {}, {}
        self.raw = []
        self.active = False

    def __call__(self, cmd, env=None, input=None, **kw):
        cmd = list(cmd)
        self.users.append(cmd[2] if cmd[0] == "setpriv" else "root")
        if cmd[0] == "setpriv":
            cmd = cmd[cmd.index("--") + 1:]
        self.raw.append(list(cmd))
        self.inputs.append(input)
        if cmd[1:3] == ["--password-file", "/dev/stdin"]:   # the keeper's restic: password on stdin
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
        out = self.out.get(verb, "")
        if verb == "backup" and not out:
            out = json.dumps({"message_type": "summary", "data_added": 1_000_000, "total_files_processed": 7})
        return subprocess.CompletedProcess(cmd, self.rc.get(verb, 0), out, self.err.get(verb, ""))

    def verbs(self):
        return [c[1] if c[0] != "systemctl" else "systemctl " + c[1] for c in self.calls]


class Base(unittest.TestCase):
    URL = "rest:http://100.64.0.2:8484/oakbox/"

    def setUp(self):
        self.d = tempfile.mkdtemp()
        names = ("PASS_FILE", "STATE", "EXTRA_EXCLUDES", "REMOTE_FILE", "SERVE_ETC", "SERVE_DROPIN", "SERVE_STATE",
                 "REST_SERVER", "SERVE_LIB", "SERVE_CACHE", "SEEN_FILE", "HTPASSWD", "SERVE_DROPINS",
                 "same_drive_as_system", "check_serve_dir", "serve_ids", "reachable", "this_machine", "own_tree")
        self.saved = {n: getattr(bk, n) for n in names}
        self.saved_sb = (sb.log_event, sb.CONF_PATH, sb.tailscale_ip4, bk.shutil.which)
        for n in names[:11]:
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
        self.assertEqual(self.go(self.URL), 1)
        self.assertEqual(self.run.calls, [])                    # restic never started (it would retry for minutes)
        self.assertIn("isn't answering", json.loads(rd(bk.STATE))["error"])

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
        self.assertEqual(self.run.verbs(), ["backup", "forget"])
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
        self.dir = os.path.join(self.d, "machines")
        self.conf(BACKUP_SERVE_DIR=self.dir)

    def systemctl(self):
        return [c[1:] for c in self.run.calls if c[0] == "systemctl"]

    def snap(self, name, sid, claimed, arrived, tags=("hourly",), host=None):
        """A snapshot of `name`'s repository: what restic lists (claimed time) and its file (arrival time)."""
        p = os.path.join(self.dir, name, "snapshots", sid)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        open(p, "w").close()
        os.utime(p, (arrived, arrived))
        return {"id": sid, "time": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(claimed)) +
                time.strftime("%z", time.localtime(claimed))[:3] + ":" + time.strftime("%z", time.localtime(claimed))[3:],
                "hostname": host or name, "tags": list(tags)}

    def test_apply_writes_address_quota_and_starts_once(self):
        res = bk.serve_apply(self.run)
        self.assertTrue(res["ok"])
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        env = bk.read_env(os.path.join(bk.SERVE_ETC, "env"))
        self.assertEqual((env["BACKUP_SERVE_DIR"], env["BACKUP_SERVE_LISTEN"]), (self.dir, "100.64.0.2:8484"))
        v = os.statvfs(self.dir)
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
        self.assertIn(["enable", bk.PRUNE_TIMER, bk.SERVE_UNIT, "sharedbox-backup.timer"], sc)
        self.assertIn(["restart", bk.SERVE_UNIT], sc)
        self.assertEqual(json.loads(rd(bk.SERVE_STATE))["listen"], "100.64.0.2:8484")
        self.run.calls.clear()
        bk.serve_apply(self.run)                         # nothing changed: no restart, no reload
        self.assertFalse([c for c in self.systemctl() if c[0] in ("restart", "reload", "daemon-reload")])
        self.conf(BACKUP_SERVE_MAX_GB="200")
        bk.serve_apply(self.run)
        self.assertEqual(bk.read_env(os.path.join(bk.SERVE_ETC, "env"))["BACKUP_SERVE_MAX_BYTES"], str(200 << 30))
        self.assertIn(["restart", bk.SERVE_UNIT], self.systemctl())

    def test_needs_tailscale_and_never_listens_elsewhere(self):
        sb.tailscale_ip4 = lambda: None
        with self.assertRaises(ValueError):
            bk.serve_apply(self.run)
        self.assertFalse([c for c in self.systemctl() if c[0] == "restart"])

    def test_off_without_a_folder(self):
        self.conf(BACKUP_SERVE_DIR="")
        bk.serve_apply(self.run)
        self.assertEqual(self.systemctl(), [["disable", "--now", bk.SERVE_UNIT, bk.PRUNE_TIMER]])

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
        self.assertEqual(self.run.inputs[i], rec["repo_password"] + "\n")
        self.assertEqual(self.run.raw[i][1:3], ["--password-file", "/dev/stdin"])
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
        res = bk.use_remote(key + "\n", "birchbox", self.run)
        self.assertTrue(res["ok"])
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

    def test_prune_keeps_real_history_when_fakes_claim_future_dates(self):
        """The attack: a broken-into machine uploads 24 snapshots dated in the future so that a keep-24-hourly
        policy keeps only them. They fill no slot and are never forgotten; real history is thinned as usual, by
        arrival, and the last 14 days are kept; it's reported once."""
        self.prune_setup()
        now = time.time()
        real = [self.snap("oakbox", f"{i:064x}", now - i * 3 * 86400, now - i * 3 * 86400) for i in range(1, 30)]
        fake = [self.snap("oakbox", f"f{i:063x}", now + (i + 1) * 86400, now - 60 - i * 7) for i in range(24)]
        self.run.out["snapshots"] = json.dumps(real + fake)
        self.assertEqual(bk.serve_prune(self.run, now=now), 0)
        gone = self.forgotten()
        self.assertTrue(gone)                                         # pruning goes on: the quota doesn't fill
        self.assertFalse({x for x in gone if x[0] == "f"})            # fakes: never forgotten
        self.assertFalse({f"{i:064x}" for i in range(1, 5)} & gone)   # real, last 14 days: kept
        self.assertLess(len(gone), 29)                                # real history kept per the policy
        m = json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]
        self.assertEqual((m["future"], m["ok"]), (24, True))
        self.assertIn("dated later than they arrived", m["warning"])
        self.assertEqual(self.events.count("backup_future_snapshots"), 1)
        bk.serve_prune(self.run, now=now)                   # reported once, not every day
        self.assertEqual(self.events.count("backup_future_snapshots"), 1)

    def test_plan_compares_with_arrival_not_now(self):
        now = time.time()
        snaps = [{"id": "a" * 64, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400)),
                  "tags": ["hourly"], "hostname": "x"}]
        _f, future = bk.plan_forget(snaps, {"a" * 64: now - 3 * 86400}, now, 14)
        self.assertEqual(len(future), 1)          # made "yesterday" but arrived 3 days ago: dated later than arrival

    def test_a_copied_folder_forgets_nothing_until_accepted(self):
        """Copied without keeping file times (cp -r, rsync without -t, a restore): every snapshot file has one
        time. Judging by it, 14 days later the prune would keep 1 of 129."""
        self.prune_setup()
        now = time.time()
        copied = now - 15 * 86400
        snaps = [self.snap("oakbox", f"{h:064x}", now - (15 + h) * 86400, copied) for h in range(129)]
        self.run.out["snapshots"] = json.dumps(snaps)
        self.assertEqual(bk.serve_prune(self.run, now=now), 1)
        self.assertEqual(self.forgotten(), set())
        m = json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]
        self.assertTrue(m["prune"]["unclear"])
        self.assertIn("copied or restored", m["prune"]["error"])
        self.assertIn("box backup accept oakbox", m["prune"]["error"])
        self.assertEqual(self.events.count("backup_times_unclear"), 1)
        self.assertEqual(stat.S_IMODE(os.stat(bk.SEEN_FILE).st_mode), 0o600)
        # a person looked: the snapshots count from when they were made; pruning thins them out sensibly
        res = bk.serve_accept("oakbox", self.run, now=now)
        self.assertTrue(res["ok"], res)
        self.run.calls.clear()
        self.assertEqual(bk.serve_prune(self.run, now=now), 0)
        kept = 129 - len(self.forgotten())
        self.assertTrue(10 <= kept <= 38, kept)

    def test_recorded_arrival_is_never_replaced_by_a_later_file_time(self):
        self.prune_setup()
        now = time.time()
        snaps = [self.snap("oakbox", f"{h:064x}", now - h * 86400, now - h * 86400) for h in range(40)]
        bk.serve_refresh(now)                               # the hourly check records them
        seen = json.loads(rd(bk.SEEN_FILE))["oakbox"]
        self.assertEqual(len(seen), 40)
        for sid in seen:                                    # later: the folder is copied, times become "now"
            p = os.path.join(self.dir, "oakbox", "snapshots", sid)
            os.utime(p, (now, now))
        self.run.out["snapshots"] = json.dumps(snaps)
        self.assertEqual(bk.serve_prune(self.run, now=now), 1)
        self.assertEqual(self.forgotten(), set())
        self.assertIn("changed time", json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]["prune"]["error"])
        self.assertEqual(json.loads(rd(bk.SEEN_FILE))["oakbox"][f"{5:064x}"][0], round(now - 5 * 86400, 3))
        bk.serve_accept("oakbox", self.run, now=now)        # moved times taken as they are; arrivals kept
        self.run.calls.clear()
        self.assertEqual(bk.serve_prune(self.run, now=now), 0)
        self.assertTrue(self.forgotten())

    def test_every_keeper_restic_call_gets_the_password_on_stdin(self):
        self.prune_setup()
        now = time.time()
        snaps = [self.snap("oakbox", f"{h:064x}", now - h * 86400, now - h * 86400) for h in range(40)]
        self.run.out["snapshots"] = json.dumps(snaps)
        bk.serve_prune(self.run, now=now)
        pw = json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))["repo_password"]
        restic = [i for i, c in enumerate(self.run.calls) if c[0] != "systemctl"]
        self.assertEqual({self.run.calls[i][1] for i in restic}, {"snapshots", "forget", "prune"})
        for i in restic:
            self.assertEqual(self.run.inputs[i], pw + "\n")
            self.assertEqual(self.run.raw[i][1:3], ["--password-file", "/dev/stdin"])
            self.assertFalse([k for k in self.run.envs[i] if k.startswith("RESTIC_PASSWORD")])

    def test_prune_judges_by_arrival_and_never_forgets_the_last_14_days(self):
        self.prune_setup()
        now = time.time()
        snaps = []
        for h in range(0, 24 * 40, 1):               # one snapshot an hour for 40 days, honestly dated
            t = now - h * 3600
            snaps.append(self.snap("oakbox", f"{h:064x}", t, t))
        # backdated fakes that arrived just now: they only fill the current buckets, never push out old ones
        snaps += [self.snap("oakbox", f"b{i:063x}", now - (60 + i) * 86400, now - 30 - i * 3) for i in range(5)]
        snaps.append(self.snap("oakbox", "e" * 64, now - 50 * 86400, now - 50 * 86400, tags=("manual",)))
        self.run.out["snapshots"] = json.dumps(snaps)
        self.assertEqual(bk.serve_prune(self.run, now=now), 0)
        forgotten = self.forgotten()
        arrived = {s["id"]: now - int(s["id"], 16) * 3600 for s in snaps if s["id"][0] == "0"}
        self.assertTrue(forgotten)
        self.assertFalse({i for i in forgotten if now - arrived.get(i, now) < 14 * 86400 - 60})   # last 14 days kept
        self.assertNotIn("e" * 64, forgotten)                                                 # untagged: kept
        self.assertFalse({i for i in forgotten if i[0] == "b"})                               # arrived now: kept
        forget = next(c for c in self.run.calls if c[1] == "forget")
        self.assertEqual(forget[2:4], ["--retry-lock", "30m"])
        prune = next(c for c in self.run.calls if c[1] == "prune")
        self.assertIn("--retry-lock", prune)
        self.assertEqual({u for u, c in zip(self.run.users, self.run.calls) if c[0] != "systemctl"}, {bk.SERVE_USER})
        self.assertIn(["try-restart", bk.SERVE_UNIT], self.systemctl())   # the quota is recounted
        st = json.loads(rd(bk.SERVE_STATE))["machines"]["oakbox"]
        self.assertEqual((st["prune"]["ok"], st["prune"]["forgot"]), (True, len(forgotten)))
        self.assertGreaterEqual(st["newest"], int(now) - 60)

    def test_plan_keeps_the_policy_by_arrival(self):
        now = time.mktime((2030, 6, 30, 12, 0, 0, 0, 0, -1))
        snaps, received = [], {}
        for h in range(24 * 200):
            sid = f"{h:064x}"
            received[sid] = now - h * 3600
            snaps.append({"id": sid, "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(received[sid])),
                          "hostname": "oakbox", "tags": ["hourly"]})
        forget, future = bk.plan_forget(snaps, received, now, 0)
        kept = len(snaps) - len(forget)
        self.assertEqual(future, [])
        self.assertTrue(30 <= kept <= 24 + 7 + 4 + 3, kept)       # buckets overlap: at most 38, at least 30

    def test_prune_failure_is_reported_once_even_without_stderr(self):
        self.prune_setup()
        now = time.time()
        old = [self.snap("oakbox", f"{i:064x}", now - (20 + i) * 86400, now - (20 + i) * 86400) for i in range(40)]
        self.run.out["snapshots"] = json.dumps(old)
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
        self.run.rc["snapshots"] = 1                        # can't even list: no forget at all
        self.run.calls.clear()
        self.assertEqual(bk.serve_prune(self.run, now=now), 1)
        self.assertNotIn("forget", self.run.verbs())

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
        # a repository written by root before (an older version): chowned to the server's account, once
        rec = json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))
        rec.pop("owned")
        bk.write_secret_json(os.path.join(bk.SERVE_ETC, "oakbox.json"), rec)
        bk.serve_apply(self.run)
        bk.serve_apply(self.run)
        self.assertEqual(self.owned, [os.path.join(d, "oakbox")])
        self.assertTrue(json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))["owned"])

    def test_refuses_a_folder_inside_around_or_equal_to_its_own_backups(self):
        bk.check_serve_dir = self.saved["check_serve_dir"]
        own = os.path.join(self.d, "drive", "restic")
        self.conf(BACKUP_DIR=own)
        for d in (own, os.path.join(own, "machines"), os.path.join(self.d, "drive")):
            with self.assertRaisesRegex(ValueError, "inside each other", msg=d):
                bk.check_serve_dir(d)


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

    def test_uninstall_removes_the_binary_and_drop_ins_and_keeps_the_data(self):
        un = rd(os.path.join(ROOT, "uninstall.sh"))
        for p in ("sharedbox-backup-serve.service.d", "sharedbox-backup-prune.service.d", "/opt/sharedbox/rest-server",
                  "/usr/local/bin/rest-server"):
            self.assertIn(p, un)
        self.assertNotIn("rm -rf /etc/sharedbox/backup-serve", un)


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
            "elmbox": {"allowed": True, "newest": now - 60, "prune": {"ok": True, "future": 3,
                                                                     "warning": "3 snapshot(s) dated later"}},
            "ashtree": {"allowed": True, "newest": now - 60, "times_problem": "copied",
                        "prune": {"ok": False, "unclear": True, "error": "copied; box backup accept ashtree"}},
            "oldbox": {"allowed": False, "newest": now - 90 * 86400}})
        r = {f["name"]: f for f in tune.check_backup_serve(now, active=True, ip="100.64.0.2")}
        self.assertTrue(r["backup server"]["ok"])
        self.assertTrue(r["newest backup of oakbox"]["ok"])
        self.assertFalse(r["newest backup of ashbox"]["ok"])
        self.assertIn("prune failing", r["pruning of ashbox"]["now"])
        self.assertIn("dated later", r["backups of elmbox"]["now"])
        self.assertIn("box backup accept ashtree", r["backup times of ashtree"]["why"])
        self.assertNotIn("pruning of ashtree", r)
        self.assertNotIn("newest backup of oldbox", r)               # not allowed any more: no warning
        self.assertNotIn("backup server address", r)
        r = {f["name"]: f for f in tune.check_backup_serve(now, active=False, ip="100.64.0.7")}
        self.assertFalse(r["backup server"]["ok"])
        self.assertIn("box backup serve", r["backup server address"]["why"])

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
        src = rd(os.path.join(LIB, "box"))
        body = src[src.index("def cmd_backup("):src.index("def backup_status_text(")]
        self.assertIn("if not a.raw or sys.stdout.isatty():", body)
        self.assertIn('"ssh", "-o", "BatchMode=yes"', body)
        self.assertIn('"--raw"', body)
        self.assertNotIn("sys.stdin", body)                       # the key is never read from a person or a paste
        self.assertNotIn("print(key", body)
        self.assertIn('wipe=op == "key"', body)                   # the reply holding the key is emptied once read
        ar = src[src.index("def admin_request("):src.index("# ---------- issues")]
        self.assertIn('open(reply, "w").close()', ar)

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

    def test_another_machine_is_named(self):
        self.conf("BACKUP_DIR=rest:http://100.64.0.2:8484/oakbox/\nBOXES=birchbox=100.64.0.2\n")
        r = tune.check_backup()[0]
        self.assertIn("birchbox", r["want"] if "want" in r else json.dumps(r))
        self.assertIn("another machine", json.dumps(r))


if __name__ == "__main__":
    unittest.main()
