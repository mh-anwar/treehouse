"""The disk reserve (lib/sbreserve.py): sizes, when it is let go and made again, what grew, and what the owner reads."""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(HERE, "..", "lib"))
import sbcommon as sb  # noqa: E402
import sbproblems  # noqa: E402
import sbreserve as R  # noqa: E402

GB, MB, NOW = 1 << 30, 1 << 20, 1_800_000_000
_l = importlib.machinery.SourceFileLoader("sbhealth_reserve", os.path.join(HERE, "..", "lib", "sharedbox-health"))
health = importlib.util.module_from_spec(importlib.util.spec_from_loader(_l.name, _l))
_l.exec_module(health)


class Size(unittest.TestCase):
    def test_a_few_gb_and_less_on_small_disks(self):
        self.assertEqual([R.size_for("auto", n * GB) // MB for n in (4, 10, 20, 100, 500, 4000)], [0, 256, 409, 2048, 4096, 4096])

    def test_the_setting(self):
        for off in ("off", "0", "no", "nonsense", "-3"):
            self.assertEqual(R.size_for(off, 500 * GB), 0, off)
        self.assertEqual((R.size_for("8G", 500 * GB), R.size_for("500m", 500 * GB), R.size_for("80G", 100 * GB)),
                         (8 * GB, 500 * MB, 10 * GB))
        self.assertEqual(R.size_for(None, 500 * GB), 4 * GB)


class Steps(unittest.TestCase):
    """A disk of 100 GB whose free space the test sets; the file is real, just small."""
    def setUp(self):
        self.d = tempfile.mkdtemp(dir=sbtestenv.TMP)
        self.path, self.free, self.rec = os.path.join(self.d, "reserve"), 50 * GB, {}
        p = mock.patch.object(R, "size_for", lambda s, total: 0 if s == "off" else 4 * MB)
        p.start()
        self.addCleanup(p.stop)

    def minute(self, now, setting="auto"):
        self.rec = R.step(self.d, self.path, setting, self.rec, now, lambda f: (self.free, 100 * GB))
        return self.rec["state"]

    def test_made_let_go_and_made_again(self):
        self.assertEqual(self.minute(NOW), "none")                        # not at first sight
        self.assertEqual(self.minute(NOW + 601), "kept")
        self.assertGreaterEqual(os.stat(self.path).st_blocks * 512, 4 * MB)   # real blocks, not a hole
        self.free = 3 * MB
        self.assertEqual(self.minute(NOW + 660), "kept")                  # half of it is the line
        self.free = MB
        self.assertEqual((self.minute(NOW + 720), os.path.exists(self.path)), ("freed", False))
        self.assertEqual((self.rec["freed"], self.rec["left"]), (NOW + 720, MB))
        self.free = 5 * MB
        self.assertEqual(self.minute(NOW + 9000), "freed")                # what it gave back is no room yet
        self.free = 20 * MB
        self.assertEqual(self.minute(NOW + 9060), "freed")
        self.free = 5 * MB                                                # room for a moment only
        self.minute(NOW + 9120)
        self.free = 20 * MB
        self.assertEqual(self.minute(NOW + 9800), "freed")
        self.assertEqual(self.minute(NOW + 10401), "kept")

    def test_switched_off_it_goes(self):
        self.minute(NOW)
        self.minute(NOW + 601)
        self.assertEqual((self.minute(NOW + 660, "off"), os.path.exists(self.path)), ("off", False))

    def test_something_else_with_its_name_is_left_alone(self):
        os.symlink("/etc/hostname", self.path)
        self.free = 0
        self.assertEqual((self.minute(NOW), os.path.islink(self.path)), ("foreign", True))

    def test_a_filesystem_that_gives_no_blocks_keeps_no_file(self):
        with mock.patch.object(R.os, "posix_fallocate", side_effect=OSError(95, "not supported")):
            self.minute(NOW)
            self.assertEqual((self.minute(NOW + 601), os.path.exists(self.path)), ("none", False))


class Places(unittest.TestCase):
    TABLE = R.mounts("22 1 259:2 / / rw,relatime shared:1 - ext4 /dev/nvme0n1p2 rw\n"
                     "30 22 259:2 /home /home rw,relatime - ext4 /dev/nvme0n1p2 rw\n"
                     "31 22 0:40 / /tmp rw - tmpfs tmpfs rw\n"
                     "32 22 8:1 / /mnt/my\\040films ro - ext4 /dev/sda1 ro\n")

    def test_one_per_disk_whatever_is_mounted_where(self):
        self.assertEqual([p[0] for p in R.places(self.TABLE, dev=lambda p: 1)], ["/"])
        self.assertEqual([p[0] for p in R.places(self.TABLE, dev=hash)], ["/", "/home"])
        self.assertEqual(R.places(self.TABLE, (("/tmp/x", "/tmp/x/f"), ("/mnt/my films", "/mnt/my films/f")), dev=hash), [])


class Grew(unittest.TestCase):
    HOMES = {"/home/ada": "ada", "/home/bob": "bob"}

    def test_named_by_project_a_friends_only_by_account(self):
        for path, want in (("/home/ada/render/out/1.png", "ada's ~/render"), ("/home/ada/.cache/uv/x/y", "ada's ~/.cache/uv"),
                           ("/home/ada/.local/share/docker/a/b", "ada's ~/.local/share/docker"), ("/home/ada/big", "ada's ~"),
                           ("/home/bob/secret-plan/a", "bob's files"), ("/var/lib/docker/overlay2/x", R.SAID["/var/lib/docker"]),
                           ("/var/lib/postgres/x", "/var/lib"), ("/core", "/")):
            self.assertEqual(R.place_of(path, self.HOMES, {"ada"}), want, path)

    def test_a_big_file_seen_twice_counts_once(self):
        got = R.tally(["7 4096 /home/ada/x/a", "7 4096 /home/ada/x/b", "8 8 /home/ada/x/c", "garbage"], self.HOMES, {"ada"})
        self.assertEqual(got, {"ada's ~/x": 4097 * 512 + 7 * 512})

    def test_new_files_and_deleted_ones_still_open(self):
        d = tempfile.mkdtemp(dir=sbtestenv.TMP)
        os.makedirs(os.path.join(d, "ada", "render"))
        with open(os.path.join(d, "ada", "render", "f"), "wb") as f:
            f.write(b"x" * 3 * MB)
        with open(os.path.join(d, "gone"), "wb") as f, mock.patch.object(R, "WORTH_SAYING", MB):
            f.write(b"x" * 5 * MB)
            f.flush()
            os.unlink(f.name)
            got = R.grew(d, {os.path.join(d, "ada"): "ada"}, {"ada"}, lambda u: "ada")
        self.assertIn("ada's ~/render", [what for _, what in got])
        self.assertTrue(any(what.startswith("deleted files that ") and n >= 5 * MB for n, what in got), got)


class Said(unittest.TestCase):
    CFG = {"DISK_CRITICAL_FREE_PCT": "10", "DISK_LOW_FREE_PCT": "20"}

    def said(self, **disk):
        return health.disk_problems(self.CFG, {"disks": [{"mount": "/", "free_pct": 1.2, **disk}]})

    def test_one_problem_that_names_what_grew(self):
        [(level, text)] = self.said(freed=NOW, grew=[[38 * GB, "ada's ~/render"]], files_pct=60)
        self.assertEqual(level, "red")
        self.assertIn("38 GB ada's ~/render", text)
        self.assertIn("T3 can't save", text)
        self.assertTrue(sb.EMERGENCY_RE.search(text))
        plain = self.said()[0][1]
        self.assertEqual(*(sbproblems.classify(t, "birchbox", "ada")["key"] for t in (text, plain)))
        self.assertEqual(health.alert_key(text), health.alert_key(plain))

    def test_no_room_for_more_files(self):
        [(level, text)] = self.said(free_pct=50, files_pct=1)
        self.assertEqual((level, sbproblems.classify(text, "b", "ada")["kind"]), ("red", "disk-full"))
        self.assertEqual(self.said(free_pct=50, files_pct=None), [])      # btrfs has no such limit

    def test_a_home_disk_of_its_own_counts_too(self):
        g = {"disks": [{"mount": "/", "free_pct": 60}, {"mount": "/home", "free_pct": 4}]}
        self.assertIn("4% free on /home", health.disk_problems(self.CFG, g)[0][1])

    def test_the_sample_lets_go_before_it_writes_anything(self):
        order = []
        with mock.patch.object(health.sbreserve, "run", lambda *a: order.append("reserve") or ["/"]), \
                mock.patch.object(health.subprocess, "run", lambda cmd, **k: order.append(cmd[-1])), \
                mock.patch.object(health.sb, "log_event"), \
                mock.patch.object(health.os, "makedirs", side_effect=OSError(28, "No space left on device")):
            self.assertRaises(OSError, health.cmd_sample, {}, types.SimpleNamespace())
        self.assertEqual(order, ["reserve", R.UNIT])


if __name__ == "__main__":
    unittest.main()
