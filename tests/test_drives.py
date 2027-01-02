"""The machine's drives (lib/sbdrives.py): which one is used, and idle folders in /tmp that go there and never get lost.
    python3 -m unittest tests.test_drives -v"""

import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbclean  # noqa: E402
import sbdrives as D  # noqa: E402

DAY = 86400
ATA = """SMART overall-health self-assessment test result: {}
  5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always       -       {}
197 Current_Pending_Sector  0x0032   100   100   000    Old_age   Always       -       0
199 UDMA_CRC_Error_Count    0x0032   200   200   000    Old_age   Always       -       {}
"""


class Look(unittest.TestCase):
    def test_off_and_excluded_mounts_get_no_idle_pass(self):
        self.assertTrue(D.enabled({}, "/data"))
        self.assertFalse(D.enabled({"SPARE_DRIVES": "off"}, "/data"))
        self.assertFalse(D.enabled({"SPARE_DRIVES_SKIP": "/spare /data"}, "/data"))

    def test_health(self):
        self.assertEqual(D.smart_verdict(ATA.format("PASSED", 0, 15)), ({"reallocated": 0, "pending": 0, "cable": 15}, []))
        self.assertEqual(D.smart_verdict(ATA.format("PASSED", 0, 15), {"cable": 15})[1], [])       # old errors stay counted
        self.assertIn("connection", D.smart_verdict(ATA.format("PASSED", 0, 16), {"cable": 15})[1][0])
        self.assertIn("damaged", D.smart_verdict(ATA.format("PASSED", 8, 0))[1][0])
        self.assertIn("failing", D.smart_verdict(ATA.format("FAILED!", 0, 0))[1][0])
        nvme = "Percentage Used:   {}%\nMedia and Data Integrity Errors:    {}\n"
        self.assertEqual(D.smart_verdict(nvme.format(4, 0))[1], [])
        self.assertEqual(len(D.smart_verdict(nvme.format(97, "1,204"))[1]), 2)
        self.assertEqual(D.smart_verdict(""), ({}, []))

    def test_inventory(self):
        tree = {"blockdevices": [
            {"name": "nvme0n1", "type": "disk", "size": 500, "model": "Fast  One", "tran": "nvme", "rota": False, "children": [
                {"path": "/dev/nvme0n1p1", "type": "part", "size": 500, "fstype": "crypto_LUKS", "children": [
                    {"path": "/dev/mapper/x", "type": "crypt", "size": 499, "fstype": "ext4", "uuid": "u1", "mountpoints": ["/", "/home"]}]}]},
            {"name": "sda", "type": "disk", "size": 900, "tran": "sata", "rota": True, "mountpoints": [None]},
            {"name": "sdb", "type": "disk", "size": 32, "tran": "usb", "rota": False, "rm": True},
            {"name": "zram0", "type": "disk", "size": 8}, {"name": "sr0", "type": "rom", "size": 1}]}
        got = D.inventory(tree)
        self.assertEqual([(d["name"], d["kind"], d["removable"]) for d in got],
                         [("nvme0n1", "NVMe", False), ("sda", "hard disk", False), ("sdb", "USB drive", True)])
        self.assertEqual(got[0]["parts"][1]["mounts"], ["/", "/home"])
        self.assertEqual(got[1]["parts"], [{"path": None, "fstype": "", "size": 900, "uuid": "", "mounts": []}])

    def test_the_place(self):
        def row(point, room, backups=False, why=()):
            return {"point": point, "room": room, "backups": backups, "why": list(why)}
        g = D.GB
        self.assertEqual(D.choose([row("/data", 90 * g, True), row("/data2", 20 * g)])["point"], "/data2")
        self.assertEqual(D.choose([row("/data", 90 * g, True), row("/data2", 20 * g, why=["it is worn out"])])["point"], "/data")
        self.assertIsNone(D.choose([row("/data", 10)]))
        tenth = lambda t: t // 10  # noqa: E731
        self.assertEqual(D.room_for_idle(300 * g, 500 * g, 0, False, tenth), 250 * g)
        self.assertEqual(D.room_for_idle(200 * g, 500 * g, 0, True, tenth), 50 * g)
        self.assertEqual(D.room_for_idle(160 * g, 500 * g, 40 * g, True, tenth), 10 * g)    # what it holds counts
        self.assertEqual(D.room_for_idle(20 * g, 500 * g, 0, False, tenth), 0)

    def test_a_command_that_never_ends_is_left_behind(self):
        t = time.time()
        self.assertEqual(D.ask([sys.executable, "-c", "import time; time.sleep(60)"], 0.5), (None, ""))
        self.assertLess(time.time() - t, 10)
        with mock.patch.object(D, "PROBE", "import time; time.sleep(60)"):
            self.assertEqual(D.probe("/nowhere", timeout=0.5)[0], "hangs")

    def test_a_drive_list_that_is_slow_once_gets_a_second_try(self):
        """lsblk takes no time normally; on a swamped machine it once missed its 30 s and the hourly pass failed."""
        import importlib.machinery
        import importlib.util
        import types
        path = os.path.join(sbtestenv.LIB, "sharedbox-janitor")
        loader = importlib.machinery.SourceFileLoader("sbjanitor_drives_test", path)
        jan = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(jan)
        answers = iter([(None, ""), (0, '{"blockdevices": []}')])
        asked = []
        with mock.patch.object(D, "ask", lambda cmd, timeout, data=None: asked.append(timeout) or next(answers)), \
                mock.patch.object(jan, "drive_places", lambda cfg, tree, old: []), \
                mock.patch.object(jan, "tmp_in_memory", lambda: False), \
                mock.patch.object(D, "STATE", os.path.join(tempfile.mkdtemp(dir=sbtestenv.TMP), "drives.json")), \
                mock.patch("builtins.print"):
            jan.cmd_drives({}, types.SimpleNamespace(dry_run=True))
        self.assertEqual(asked, [30, 120])
        answers = iter([(None, ""), (None, "")])
        with mock.patch.object(D, "ask", lambda cmd, timeout, data=None: next(answers)), \
                self.assertRaisesRegex(SystemExit, "didn't answer"):
            jan.cmd_drives({}, types.SimpleNamespace(dry_run=True))

    def test_probe_and_backups(self):
        with tempfile.TemporaryDirectory() as d:
            said, free, total = D.probe(d)
            self.assertEqual((said, os.listdir(d)), ("ok", []))
            self.assertTrue(0 < free <= total)
            self.assertEqual(D.probe(d + "/gone")[0], "error")
            self.assertFalse(D.has_backups(d))
            for n in ("config", "keys", "snapshots", "index"):
                os.makedirs(f"{d}/copies/birchbox/{n}")
            self.assertTrue(D.has_backups(d))


class Idle(unittest.TestCase):
    def setUp(self):
        self.top = os.path.realpath(tempfile.mkdtemp(prefix="sbdrives-"))
        self.addCleanup(shutil.rmtree, self.top, True)
        self.tmp, self.home = self.top + "/tmp", self.top + "/home"
        self.dest = f"{self.top}/data/{D.FOLDER}/{os.getuid()}"
        for d in (self.tmp, self.home):
            os.makedirs(d)
        os.makedirs(self.dest, 0o700)
        # a file's change time can't be set back: hours are made of seconds here instead
        for name, v in (("WORTH_MOVING", 60000), ("GB", 0)):
            p = mock.patch.object(D, name, v)
            p.start()
            self.addCleanup(p.stop)
        self.used = set()

    def folder(self, name, size=80000):
        p = os.path.join(self.tmp, name)
        os.makedirs(p + "/sub")
        for f in ("/a", "/sub/b"):
            with open(p + f, "w") as fh:
                fh.write("x" * size)
        os.link(p + "/a", p + "/hard")
        os.symlink("sub/b", p + "/soft")
        return p

    def go(self, days=0.3, **plan):
        """A pass, seen from `days` later."""
        plan = {"dest": self.dest, "room": 1 << 30, "want": 0, "move": True, "min_days": 2, "keep_days": 14,
                "tmp_dirs": [self.tmp], **plan}
        return D.idle_pass(plan, now=time.time() + days * DAY, in_use=lambda: self.used, home=self.home)

    def copies(self):
        return sorted(os.listdir(self.dest))

    def no_walk(self, **plan):
        """The top-level facts alone should rule out every folder in this pass."""
        with mock.patch.object(os, "scandir", wraps=os.scandir) as walk:
            self.go(**plan)
        walk.assert_not_called()

    def test_an_idle_folder_moves_and_its_path_goes_on_working(self):
        p = self.folder("render")
        self.no_walk(days=0.1)     # used 2.4 hours ago
        # A nested read matters even if the folder and all change times look old.
        now = time.time()
        os.utime(p + "/sub/b", (now + 0.3 * DAY, now))
        self.assertEqual(self.go()["moved"], 0)
        self.assertEqual(self.go(days=1)["moved"], 1)
        self.assertTrue(os.path.islink(p))
        self.assertEqual(os.path.dirname(os.readlink(p)), self.dest)
        with open(p + "/soft") as f:
            self.assertEqual(len(f.read()), 80000)
        self.assertEqual(os.stat(p + "/a").st_nlink, 2)
        self.assertEqual(os.listdir(self.tmp), ["render"])  # nothing left over
        self.assertEqual(self.go()["moved"], 0)

    def test_a_folder_deleted_mid_pass_is_skipped_not_a_crash(self):
        """The idle list is made first and each folder checked later: one its owner deleted in between crashed the pass."""
        gone, kept = self.folder("gone"), self.folder("kept")
        real = D.plain

        def delete_before_check(p):
            if p == gone:
                shutil.rmtree(gone)
            return real(p)
        with mock.patch.object(D, "plain", delete_before_check):
            rep = self.go()
        self.assertEqual(rep["moved"], 1)
        self.assertTrue(os.path.islink(kept))
        self.assertFalse(os.path.lexists(gone))

    def test_what_stays(self):
        self.used = {self.folder("server") + "/sub"}
        self.folder("tmux-1000"), self.folder("tiny", 10)
        os.mkfifo(self.folder("pipe") + "/sub/fifo")
        self.assertEqual(self.go()["moved"], 0)
        self.folder("big")
        self.no_walk(room=2000)    # no folder worth moving could fit
        self.assertEqual(self.go(move=False)["moved"], 0)

    def test_used_while_it_was_copied(self):
        p, real = self.folder("render"), D.copy

        def busy(src, dst):
            ok = real(src, dst)
            with open(src + "/late", "w") as f:
                f.write("new")
            return ok
        with mock.patch.object(D, "copy", busy):
            self.assertEqual(self.go()["moved"], 0)
        self.assertFalse(os.path.islink(p))
        self.assertTrue(os.path.exists(p + "/late"))
        self.assertEqual(self.copies(), [])
        with mock.patch.object(D, "copy", lambda s, d: False):   # the drive broke off
            self.assertEqual(self.go()["moved"], 0)
        self.assertTrue(os.path.exists(p + "/a"))

    def test_a_pass_that_was_cut_off(self):
        p = self.folder("render")
        aside = D.swap(p, "", lambda a, b: None)
        self.assertFalse(os.path.lexists(p))
        part = self.dest + "/" + D.PART + "x"
        os.makedirs(part)
        os.setxattr(part, D.IDLE_TAG, D.idle_tag(part, "x"))
        self.go(move=False)
        self.assertTrue(os.path.exists(p + "/a") and not os.path.exists(aside))
        self.assertEqual(self.copies(), [])

    def test_unmanaged_entries_and_copied_labels_are_never_cleaned(self):
        p = self.folder("render")
        self.go()
        shutil.copytree(os.readlink(p), self.dest + "/duplicate", symlinks=True)
        os.makedirs(self.dest + "/" + D.PART + "other")
        original = self.folder("personal")
        os.makedirs(self.tmp + "/" + D.MOVING + "123abc-personal")
        self.go(days=20, move=False)
        self.assertEqual(self.copies(), [D.PART + "other", "duplicate"])
        self.assertTrue(os.path.isdir(original))
        self.assertTrue(os.path.isdir(self.tmp + "/" + D.MOVING + "123abc-personal"))

    def test_failed_label_keeps_the_original(self):
        p = self.folder("render")
        with mock.patch.object(os, "setxattr", side_effect=OSError):
            self.assertEqual(self.go()["moved"], 0)
        self.assertEqual(self.copies(), [])
        self.assertFalse(os.path.islink(p))
        self.assertTrue(os.path.isfile(p + "/a"))

    def test_old_ones_go_with_their_link(self):
        p = self.folder("render")
        self.go()
        self.no_walk(days=1, want=1 << 40)  # not even under pressure
        self.no_walk(days=13)               # enough room to keep it for the full 14 days
        self.assertTrue(os.path.exists(p + "/a"))
        self.assertGreater(self.go(days=3, want=1 << 40)["freed"], 0)   # sooner when that drive is short of room
        self.assertEqual((os.listdir(self.tmp), self.copies()), ([], []))

    def test_a_link_that_was_moved_home_gets_its_files(self):
        p = self.folder("render")
        self.go()
        os.rename(p, self.home + "/mine")
        self.assertEqual(self.go(days=10)["back"], 0)
        self.assertEqual(self.go(days=20)["back"], 1)
        self.assertFalse(os.path.islink(self.home + "/mine"))
        with open(self.home + "/mine/sub/b") as f:
            self.assertEqual(len(f.read()), 80000)
        self.assertEqual((self.copies(), os.listdir(self.home)), ([], ["mine"]))

    def test_nothing_goes_when_the_links_cannot_be_followed_up(self):
        p = self.folder("render")
        self.go()
        os.symlink(os.readlink(p) + "/sub", self.home + "/part")   # to something inside it
        os.unlink(p)
        self.go(days=20)
        self.assertEqual(len(self.copies()), 1)
        os.unlink(self.home + "/part")
        D_links = D.links_in_home
        with mock.patch.object(D, "links_in_home", lambda *a: None):
            D.idle_pass({"dest": self.dest, "room": 0, "min_days": 2, "keep_days": 14, "tmp_dirs": [self.tmp]},
                        now=time.time() + 20 * DAY, in_use=set, search=D.links_in_home, home=self.home)
        self.assertEqual(len(self.copies()), 1)                    # the search broke off
        self.assertIs(D.links_in_home, D_links)
        self.go(days=20)
        self.assertEqual(self.copies(), [])

    def test_the_cleanup_of_tmp_leaves_the_links_alone(self):
        p = self.folder("render")
        self.go()
        plan = {"cache_ttl_days": 30, "tmp_ttl_days": 1, "tmp_dirs": [self.tmp]}
        table = f"1 1 8:1 / {self.top}/data rw - ext4 /dev/x rw\n"
        later = time.time() + 5 * DAY
        with mock.patch("builtins.open", mock.mock_open(read_data=table)):
            self.assertTrue(sbclean.on_other_drive(p))
        with mock.patch.object(sbclean, "on_other_drive", return_value=True):
            sbclean.clean_caches(plan, self.home, later, set(), False)
        self.assertTrue(os.path.islink(p))
        sbclean.clean_caches(plan, self.home, later, set(), False)   # that drive isn't mounted: a dead link
        self.assertFalse(os.path.lexists(p))
        self.assertEqual(len(self.copies()), 1)


if __name__ == "__main__":
    unittest.main()
