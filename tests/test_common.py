"""sbcommon: conf writes (the installer's config migration and every `sharedbox-admin` setting go through
set_config), per-user limits and the memory boost contract. Stdlib only, no root; systemctl is faked.
    python3 -m unittest discover -s tests -v"""

import os
import shutil
import stat
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbcommon as sb  # noqa: E402

G = 1 << 30


class SetConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbconf-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "sharedbox.conf")
        with open(self.path, "w") as f:
            f.write("# owner's note\nMEMORY_HIGH=8G\n#MEMORY_MAX=1G\nPUBLIC_URL=https://x.example\nMEMORY_HIGH=9G\n")
        os.chmod(self.path, 0o640)

    def read(self):
        with open(self.path) as f:
            return f.read()

    def test_rewrites_in_place_keeps_comments_mode_and_drops_shadowing_duplicates(self):
        sb.set_config({"MEMORY_HIGH": "16G", "BOOST_HOURS": "2"}, self.path)
        lines = self.read().splitlines()
        self.assertEqual(lines[:4], ["# owner's note", "MEMORY_HIGH=16G", "#MEMORY_MAX=1G", "PUBLIC_URL=https://x.example"])
        self.assertEqual(lines.count("MEMORY_HIGH=16G"), 1)
        self.assertNotIn("MEMORY_HIGH=9G", lines)  # a later duplicate would have won over the new value
        self.assertEqual(lines[-1], "BOOST_HOURS=2")
        cfg = sb.load_config(self.path)
        self.assertEqual((cfg["MEMORY_HIGH"], cfg["BOOST_HOURS"], cfg["MEMORY_MAX"]), ("16G", "2", sb.DEFAULTS["MEMORY_MAX"]))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o640)
        self.assertEqual([n for n in os.listdir(self.tmp) if n not in ("sharedbox.conf", ".sharedbox.conf.lock")], [])  # no temp file left

    def test_refuses_values_that_could_inject_lines(self):
        before = self.read()
        for bad in ({"PUBLIC_URL": "x\nADMIN_USERS=mallory"}, {"PUBLIC_URL": "a;rm -rf /"}, {"bad key": "1"}):
            with self.assertRaises(ValueError):
                sb.set_config(bad, self.path)
        self.assertEqual(self.read(), before)


class Limits(unittest.TestCase):
    def test_record_overrides_only_known_limit_keys(self):
        cfg = dict(sb.DEFAULTS)
        rec = {"limits": {"MEMORY_HIGH": "4G", "DISK_BUDGET_GB": "10", "CPU_QUOTA": "999%", "ExecStart": "/bin/sh"}}
        lim = sb.user_limits(cfg, rec)
        self.assertEqual(set(lim), set(sb.LIMIT_KEYS))
        self.assertEqual((lim["MEMORY_HIGH"], lim["DISK_BUDGET_GB"]), ("4G", "10"))
        self.assertEqual(lim["MEMORY_MAX"], f"{sb.auto_memory_max(cfg) >> 20}M")  # auto -> a number systemd takes

    def test_memory_is_dynamic_by_default(self):
        """No soft limit (it froze an account in place on 2026-11-20); guaranteed share + the box minus a reserve."""
        cfg = dict(sb.DEFAULTS)
        lim = sb.user_limits(cfg)
        self.assertIsNone(sb.parse_size(lim["MEMORY_HIGH"]))
        total = sb.meminfo()["MemTotal"]
        mx = sb.parse_size(lim["MEMORY_MAX"])
        self.assertEqual(sb.memory_guaranteed(lim), min(16 * G, mx))   # never above what the account may use
        want = max(G, total - 3 * G)   # the box minus the reserve, never below 1G (a small machine or VM gets the floor)
        self.assertLessEqual(mx, want)
        self.assertGreater(mx, want - (256 << 20))
        self.assertEqual(sb.parse_size(sb.user_limits(dict(cfg, MEMORY_RESERVE="999T"))["MEMORY_MAX"]), G)  # floor
        self.assertEqual(sb.user_limits(cfg, {"limits": {"MEMORY_MAX": "9G"}})["MEMORY_MAX"], "9G")  # explicit wins
        # all accounts together: protection leaves the box's own services and group servers room, never below one share
        low = sb.user_slice_low(cfg)
        if low > 16 * G:  # on small machines (CI runners) the one-share floor wins, by design
            self.assertLessEqual(low, mx - sb.parse_size(cfg["SHARED_MEMORY_MAX"]))
        self.assertGreaterEqual(low, 16 * G if total > 19 * G else 0)
        self.assertEqual(sb.user_slice_low(dict(cfg, MEMORY_RESERVE="999T")), G)   # the share, capped at the 1G floor

    def test_guarantee_never_above_the_cap_on_a_small_machine(self):
        """16G guaranteed on an 8 GB machine (cap 4.5G there) meant nothing and protected everything equally."""
        from unittest import mock
        with mock.patch.object(sb, "_read", lambda p: "MemTotal:        8000000 kB\n" if p == "/proc/meminfo" else ""):
            lim = sb.user_limits(dict(sb.DEFAULTS))
            self.assertEqual(lim["MEMORY_LOW"], lim["MEMORY_MAX"])
            self.assertLess(sb.parse_size(lim["MEMORY_MAX"]), 8 * G)
            self.assertLessEqual(sb.user_slice_low(dict(sb.DEFAULTS)), sb.parse_size(lim["MEMORY_MAX"]))


class Boost(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sbboost-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.calls = []
        for name in ("BOOSTS", "RUNTIME_CONTROL", "limited_accounts", "log_event", "_mem_available",
                     "_slice_mem_current"):
            self.addCleanup(setattr, sb, name, getattr(sb, name))
        self.addCleanup(setattr, sb.subprocess, "run", sb.subprocess.run)
        sb.BOOSTS = os.path.join(self.tmp, "boosts.json")
        sb.RUNTIME_CONTROL = os.path.join(self.tmp, "control")
        sb.limited_accounts = lambda cfg: {"sam": (2001, {"status": "active", "limits": {"MEMORY_HIGH": "8G",
                                                                                         "MEMORY_MAX": "9G"}})}
        sb.log_event = lambda *a, **k: None
        sb._slice_mem_current = lambda uid: 0
        sb.subprocess.run = lambda cmd, **k: self.calls.append(cmd) or sb.subprocess.CompletedProcess(cmd, 0, "", "")
        self.cfg = dict(sb.DEFAULTS, BOOST_MEMORY="28G", BOOST_HOURS="4")

    def test_start_keeps_the_high_max_gap_and_expires(self):
        sb._mem_available = lambda: 64 * G
        res = sb.boost_start(self.cfg, "sam", now=1000)
        self.assertEqual(res, {"ok": True, "until": 1000 + 4 * 3600, "error": ""})
        self.assertEqual(self.calls, [["systemctl", "set-property", "--runtime", "user-2001.slice",
                                       f"MemoryHigh={28 * G}", f"MemoryMax={29 * G}"]])
        self.assertEqual(sb.boosts(now=1001), {"sam": 1000 + 4 * 3600})
        self.assertEqual(sb.boosts(now=1000 + 4 * 3600), {})

    def test_refused_without_free_memory_or_account(self):
        sb._mem_available = lambda: 2 * G  # needs 28G - 8G = 20G free
        self.assertFalse(sb.boost_start(self.cfg, "sam")["ok"])
        self.assertFalse(sb.boost_start(self.cfg, "nobody")["ok"])
        self.assertEqual(self.calls, [])
        self.assertFalse(os.path.exists(sb.BOOSTS))

    def test_reconcile_ends_expired_boost_with_the_normal_limits_live(self):
        sb.write_json(sb.BOOSTS, {"sam": {"until": time.time() - 1}, "ghost": {"until": time.time() + 99}})
        sb.boost_reconcile(self.cfg)
        self.assertIn(["systemctl", "set-property", "--runtime", "user-2001.slice", "MemoryHigh=8G", "MemoryMax=9G"],
                      self.calls)
        self.assertEqual(sb.read_json(sb.BOOSTS), {})  # expired one ended, unknown account dropped



class LockFiles(unittest.TestCase):
    """Root's lock files: 0600, never through a symlink, and only one holder (a friend who can open one can hold it
    forever, since flock works on a read-only handle)."""
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sblock-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "sub", ".x.lock")

    def test_created_0600_and_loose_ones_tightened(self):
        os.close(sb.open_lock(self.path))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        os.chmod(self.path, 0o644)
        os.close(sb.open_lock(self.path))
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_refuses_a_symlink(self):
        target = os.path.join(self.tmp, "target")
        open(target, "w").close()
        os.makedirs(os.path.dirname(self.path))
        os.symlink(target, self.path)
        with self.assertRaises(OSError):
            sb.open_lock(self.path)

    def test_one_holder_and_a_timeout(self):
        import fcntl
        import threading
        with sb.file_lock(self.path):
            fd = os.open(self.path, os.O_RDONLY)   # another process's handle: flock conflicts across open files
            with self.assertRaises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.close(fd)
            got = []
            t = threading.Thread(target=lambda: got.append(self._try(0.2)))
            t.start()
            t.join()
            self.assertEqual(got, ["busy"])
        self.assertEqual(self._try(0), "ok")

    def _try(self, wait):
        try:
            with sb.file_lock(self.path, wait=wait):
                return "ok"
        except TimeoutError:
            return "busy"

    def test_set_config_uses_a_private_lock(self):
        conf = os.path.join(self.tmp, "sharedbox.conf")
        sb.set_config({"BOX_ROLE": "primary"}, path=conf)
        lock = os.path.join(self.tmp, ".sharedbox.conf.lock")
        self.assertEqual(stat.S_IMODE(os.stat(lock).st_mode), 0o600)
        with sb.file_lock(lock):
            import threading
            err = []
            t = threading.Thread(target=lambda: err.append(self._set(conf)))
            t.start()
            t.join(0.3)
            self.assertTrue(t.is_alive())   # waits for the holder
        t.join()
        self.assertEqual(err, [None])
        with open(conf) as f:
            self.assertIn("BOX_ROLE=secondary", f.read())


    def test_no_lock_file_is_opened_the_old_way(self):
        """open(LOCK, "a") makes a 0644 file any account can hold: root's locks go through sb.open_lock/file_lock."""
        import glob
        import re
        lib = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
        bad = []
        for path in glob.glob(os.path.join(lib, "*")):
            if not os.path.isfile(path):
                continue
            with open(path, errors="replace") as f:
                for n, line in enumerate(f, 1):
                    if re.search(r"\bopen\([^)]*(LOCK|lock)[^)]*,\s*\"(a|w|a\+)\"\)", line):
                        bad.append(f"{os.path.basename(path)}:{n}")
        # the skills-repo lock lives in the account's own home: no other account can open it
        self.assertEqual([b for b in bad if not b.startswith("sbboxskills.py:")], [])

    def _set(self, conf):
        sb.set_config({"BOX_ROLE": "secondary"}, path=conf)

if __name__ == "__main__":
    unittest.main()
