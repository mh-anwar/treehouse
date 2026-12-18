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
    """restic and systemctl: records every call with the restic environment it got."""

    def __init__(self):
        self.calls, self.envs, self.rc, self.err, self.out = [], [], {}, {}, {}
        self.active = False

    def __call__(self, cmd, env=None, **kw):
        self.calls.append(list(cmd))
        self.envs.append(dict(env or {}))
        if cmd[0] == "systemctl":
            if cmd[1] == "is-active":
                return subprocess.CompletedProcess(cmd, 0 if self.active else 3, "", "")
            if cmd[1] == "restart":
                self.active = True
            return subprocess.CompletedProcess(cmd, 0, "", "")
        verb = " ".join(cmd[1:3]) if cmd[1] == "cat" else cmd[1]
        if verb == "init" and env and env.get("RESTIC_REPOSITORY", "").startswith("/"):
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
                 "REST_SERVER", "same_drive_as_system", "check_serve_dir")
        self.saved = {n: getattr(bk, n) for n in names}
        self.saved_sb = (sb.log_event, sb.CONF_PATH, sb.tailscale_ip4, bk.shutil.which)
        for n in names[:8]:
            setattr(bk, n, os.path.join(self.d, n.lower()))
        open(bk.REST_SERVER, "w").close()
        bk.same_drive_as_system = lambda p: False
        bk.check_serve_dir = lambda d: None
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
        self.assertEqual(self.run.calls[0][1], "backup")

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
        excl = self.run.calls[2][self.run.calls[2].index("--exclude-file") + 1]
        self.assertFalse(os.path.exists(excl))
        self.run.calls.clear()
        self.assertEqual(self.go(repo, hour=5), 0)
        self.assertEqual(self.run.verbs(), ["backup", "forget"])
        os.unlink(bk.PASS_FILE)                 # made by this machine for that address: never silently remade
        self.assertEqual(self.go(repo), 1)

    def test_status_asks_the_remote_for_its_newest_snapshot(self):
        self.remote()
        self.conf(BACKUP_DIR=self.URL)
        self.run.out["snapshots"] = json.dumps([{"time": "2030-01-02T03:04:05.123456789+00:00", "hostname": "x"}])
        d = bk.status_data(self.run, live=True)
        self.assertEqual((d["kind"], d["where"]), ("rest", "birchbox"))
        self.assertEqual(d["remote_last"], 1893553445.123456)
        snap = self.run.calls[0]
        self.assertIn("--host", snap)
        self.assertIn("newest snapshot there", bk.status_text(d))
        self.run.rc["snapshots"] = 1
        d = bk.status_data(self.run, live=True)
        self.assertIn("didn't answer", bk.status_text(d))
        self.assertNotIn("remote_last", bk.status_data(self.run, live=False))   # not root: the notes only


class Serve(Base):
    def setUp(self):
        super().setUp()
        self.dir = os.path.join(self.d, "machines")
        self.own = os.path.join(self.d, "own", "restic")
        os.makedirs(self.own)
        open(os.path.join(self.own, "config"), "w").close()
        with open(bk.PASS_FILE, "w") as f:
            f.write("own password, chosen by hand\n")
        self.conf(BACKUP_SERVE_DIR=self.dir, BACKUP_DIR=self.own)

    def systemctl(self):
        return [c[1:] for c in self.run.calls if c[0] == "systemctl"]

    def test_apply_writes_address_and_starts_once(self):
        res = bk.serve_apply(self.run)
        self.assertTrue(res["ok"])
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        env = bk.read_env(os.path.join(bk.SERVE_ETC, "env"))
        self.assertEqual(env, {"BACKUP_SERVE_DIR": self.dir, "BACKUP_SERVE_LISTEN": "100.64.0.2:8484"})
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(bk.SERVE_ETC, "htpasswd")).st_mode), 0o600)
        self.assertIn(f"ReadWritePaths={self.dir}\n", rd(bk.SERVE_DROPIN))
        sc = self.systemctl()
        self.assertIn(["enable", bk.PRUNE_TIMER, bk.SERVE_UNIT], sc)
        self.assertIn(["restart", bk.SERVE_UNIT], sc)
        self.run.calls.clear()
        bk.serve_apply(self.run)                         # nothing changed: no restart, no reload
        self.assertFalse([c for c in self.systemctl() if c[0] in ("restart", "reload", "daemon-reload")])

    def test_needs_tailscale_and_never_listens_elsewhere(self):
        sb.tailscale_ip4 = lambda: None
        with self.assertRaises(ValueError):
            bk.serve_apply(self.run)
        self.assertFalse([c for c in self.systemctl() if c[0] == "restart"])

    def test_off_without_a_folder(self):
        self.conf(BACKUP_SERVE_DIR="")
        bk.serve_apply(self.run)
        self.assertEqual(self.systemctl(), [["disable", "--now", bk.SERVE_UNIT, bk.PRUNE_TIMER]])

    def test_allow_key_and_use_on_the_other_machine(self):
        bk.serve_apply(self.run)
        res = bk.serve_allow("oakbox", run=self.run)
        self.assertTrue(res["ok"], res)
        self.assertIn("box backup key oakbox | box backup to", res["message"])
        repo = os.path.join(self.dir, "oakbox")
        init = self.run.calls.index(next(c for c in self.run.calls if c[1:2] == ["init"]))
        ienv = self.run.envs[init]
        self.assertEqual(ienv["RESTIC_REPOSITORY"], repo)
        rec = json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(bk.SERVE_ETC, "oakbox.json")).st_mode), 0o600)
        self.assertEqual(ienv["RESTIC_PASSWORD"], rec["repo_password"])
        line = rd(os.path.join(bk.SERVE_ETC, "htpasswd")).strip()
        sha = base64.b64encode(hashlib.sha1(rec["password"].encode()).digest()).decode()
        self.assertEqual(line, f"oakbox:{{SHA}}{sha}")
        self.assertIn(["reload", bk.SERVE_UNIT], self.systemctl())   # new sign-in: SIGHUP, no restart
        key = bk.serve_key("oakbox")
        self.assertTrue(key.startswith(bk.KEY_PREFIX))
        blob = bk.parse_key(key)
        self.assertEqual(blob["url"], "rest:http://100.64.0.2:8484/oakbox/")
        # the other machine (oakbox) takes it: checks it opens, then stores it root-only and points BACKUP_DIR there
        self.conf(BACKUP_DIR="")
        self.run.calls.clear()
        self.run.envs.clear()
        res = bk.use_remote(key + "\n", "birchbox", self.run)
        self.assertTrue(res["ok"])
        self.assertEqual(self.run.calls[0][1:3], ["cat", "config"])
        self.assertIn("oakbox:" + rec["password"] + "@100.64.0.2", self.run.envs[0]["RESTIC_REPOSITORY"])
        self.assertIn(f"BACKUP_DIR={blob['url']}", rd(sb.CONF_PATH))
        self.assertEqual(bk.remote_creds(blob["url"])["repo_password"], rec["repo_password"])
        self.assertIn(["systemctl", "enable", "--now", "sharedbox-backup.timer"], self.run.calls)

    def test_use_refuses_a_wrong_machine_or_a_key_that_does_not_open(self):
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        key = bk.serve_key("oakbox")
        self.conf(BACKUP_DIR="")
        with self.assertRaisesRegex(ValueError, "oakbox is 100.64.0.3"):
            bk.use_remote(key, "oakbox", self.run)
        self.run.rc["cat config"] = 1
        with self.assertRaises(ValueError):
            bk.use_remote(key, "birchbox", self.run)
        with self.assertRaises(ValueError):
            bk.use_remote("treehouse-backup:bm9wZQ==", "birchbox", self.run)
        self.assertFalse(os.path.exists(bk.REMOTE_FILE))
        self.assertIn("BACKUP_DIR=\n", rd(sb.CONF_PATH))

    def test_reuse_links_this_machines_own_repository(self):
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", reuse=True, run=self.run)
        link = os.path.join(self.dir, "oakbox")
        self.assertEqual(os.readlink(link), os.path.realpath(self.own))
        rec = json.loads(rd(os.path.join(bk.SERVE_ETC, "oakbox.json")))
        self.assertEqual((rec["repo_password"], rec["reused"]), ("own password, chosen by hand", True))
        self.assertEqual(bk.parse_key(bk.serve_key("oakbox"))["repo_password"], "own password, chosen by hand")
        self.assertIn(self.dir, bk.excludes(self.own))      # other machines' backups aren't in this one's
        self.assertNotIn("init", [c[1] for c in self.run.calls])
        self.assertIn(f"-{os.path.realpath(self.own)}", rd(bk.SERVE_DROPIN))
        self.assertIn(["restart", bk.SERVE_UNIT], self.systemctl())   # new writable folder: restart
        os.mkdir(os.path.join(self.dir, "ashbox"))          # a folder already there is never taken over
        with self.assertRaisesRegex(ValueError, "already exists"):
            bk.serve_allow("ashbox", run=self.run)

    def test_deny_keeps_data_and_drops_the_sign_in(self):
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        bk.serve_deny("oakbox", run=self.run)
        self.assertEqual(rd(os.path.join(bk.SERVE_ETC, "htpasswd")), "")
        self.assertTrue(os.path.exists(os.path.join(self.dir, "oakbox", "config")))
        with self.assertRaises(ValueError):
            bk.serve_key("oakbox")
        bk.serve_allow("oakbox", run=self.run)              # back, same repository and password
        self.assertIn("oakbox:{SHA}", rd(os.path.join(bk.SERVE_ETC, "htpasswd")))

    def test_prune_here_for_every_machine_but_this_ones_own(self):
        bk.serve_apply(self.run)
        bk.serve_allow("oakbox", run=self.run)
        bk.serve_allow("ashbox", reuse=True, run=self.run)
        self.run.calls.clear()
        self.run.envs.clear()
        self.assertEqual(bk.serve_prune(self.run, now=100), 0)
        forgets = [e["RESTIC_REPOSITORY"] for c, e in zip(self.run.calls, self.run.envs) if c[1] == "forget"]
        self.assertEqual(forgets, [os.path.join(self.dir, "oakbox")])
        f = next(c for c in self.run.calls if c[1] == "forget")
        self.assertEqual(f[2:4], ["--tag", "hourly"])
        self.assertIn("--prune", f)
        st = json.loads(rd(bk.SERVE_STATE))
        self.assertTrue(st["oakbox"]["ok"])
        self.assertIn("own", st["ashbox"]["by"])
        self.run.rc["forget"] = 1
        self.assertEqual(bk.serve_prune(self.run), 1)
        self.assertIn("backup_prune_failed", self.events)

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
        self.assertTrue(bk.admin({"op": "serve-off"}, "ada", self.run)["ok"])
        self.assertIn("BACKUP_SERVE_DIR=\n", rd(sb.CONF_PATH))
        self.assertFalse(bk.admin({"op": "nope"}, "ada", self.run)["ok"])


class ServeFolderAndUnit(unittest.TestCase):
    def test_refuses_homes_temp_and_the_system_drive(self):
        for d in ("/home/ada/b", "/root/b", "/tmp/b", "/", "relative", "/mnt/a b"):
            with self.assertRaises(ValueError, msg=d):
                bk.check_serve_dir(d)
        with self.assertRaisesRegex(ValueError, "system drive"):
            bk.check_serve_dir("/var/lib/not-a-second-drive")

    def test_unit_is_append_only_private_and_unprivileged(self):
        unit = rd(os.path.join(ROOT, "systemd", "sharedbox-backup-serve.service"))
        start = next(ln for ln in unit.splitlines() if ln.startswith("ExecStart="))
        for flag in ("--append-only", "--private-repos", "--listen ${BACKUP_SERVE_LISTEN}", "--htpasswd-file"):
            self.assertIn(flag, start)
        self.assertNotIn("--no-auth", start)
        for line in ("CapabilityBoundingSet=\n", "ProtectSystem=strict", "NoNewPrivileges=yes", "ExecReload="):
            self.assertIn(line, unit)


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
