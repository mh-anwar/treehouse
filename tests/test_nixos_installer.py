"""The USB installer's decisions (nix/tools/treehouse-install, docs/nixos.md 2.1): which drives it offers, what it
writes for the installed system, which release it takes. The install itself is rehearsed in a VM."""
import base64
import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "lib"))
import sbcommon as sb  # noqa: E402

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "nix", "tools", "treehouse-install")


def load():
    loader = importlib.machinery.SourceFileLoader("treehouse_install", TOOL)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("treehouse_install", loader))
    loader.exec_module(mod)
    return mod


ti = load()
ti.STATE = ti.LOG = os.devnull
KEY = "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0 " + b"k" * 32).decode() + " ada@laptop"


def disk(name, **kw):
    return {"name": name, "type": "disk", "size": 500 * 10**9, "ro": False, "tran": "sata", "model": "X", **kw}


class Drives(unittest.TestCase):
    def test_never_the_stick_itself_sata_first(self):
        tree = {"blockdevices": [disk("sdc", tran="usb"), disk("nvme0n1", tran="nvme"), disk("sda"), disk("sdb", tran="usb"),
                                 disk("sr0", type="rom"), disk("sdd", size=0), disk("sde", ro=True), disk("zram0", tran=None)]}
        self.assertEqual([d["name"] for d in ti.pick_disks(tree, {"sdb"})], ["sda", "nvme0n1", "sdc"])

    def test_what_is_on_it(self):
        self.assertEqual(ti.contents(disk("sda")), "empty")
        self.assertEqual(ti.contents(disk("sda", children=[{"name": "sda1"}])), "partitions without files")
        full = disk("sda", children=[{"fstype": "ext4", "label": "photos"}], serial="S5Y7NX0R1234")
        self.assertIn('ext4 "photos"', ti.contents(full))
        # on a screen that gets photographed: no names people gave, no whole serial number
        self.assertEqual(ti.contents(full, names=False), "ext4")
        self.assertIn("1234", ti.drive_short(full))
        self.assertNotIn("NX0R", ti.drive_short(full))

    def test_partition_names(self):
        self.assertEqual(ti.part("sda", 2), "/dev/sda2")
        self.assertEqual(ti.part("nvme0n1", 2), "/dev/nvme0n1p2")

    def test_both_menus_and_final_check_exclude_removable_or_mounted_disks(self):
        target = disk("sda", serial="AB1234")
        excluded = [disk("sdb", tran="usb"), disk("sdc", rm=True), disk("mmcblk0", tran="mmc"),
                    disk("sdd", children=[{"mountpoints": [None, "/data"]}])]
        with mock.patch.object(ti, "list_disks", return_value=[*excluded, target]), mock.patch("builtins.print"), \
                mock.patch("builtins.input", side_effect=["1", "1", "ERASE"]), mock.patch.object(ti, "treehouse_drive", return_value=None), \
                mock.patch.object(ti, "holds_data", return_value=True), mock.patch.object(ti.screen, "show") as show:
            self.assertEqual(ti.choose_disk(), target)
            self.assertEqual(ti.find_drive({}), target)
            self.assertEqual(len(show.call_args.kwargs["drives"]), 1)
        for change in ({"size": target["size"] + 1}, {"disk-seq": 2}, {"rm": True}, {"mountpoints": ["/data"]}):
            with mock.patch.object(ti, "list_disks", return_value=[{**target, **change}]), mock.patch.object(ti, "holds_treehouse", return_value=False):
                for check in (ti.same_drive, ti.same_drive_alone):
                    with self.assertRaises(ti.Failed) as failed:
                        check({"disk": target})
                    self.assertEqual(failed.exception.code, "TH-33")

    def test_nothing_is_written_without_the_word(self):
        a = {"disk": disk("sda"), "host": "birchbox", "owner": "ada"}
        with mock.patch.object(ti, "questions", return_value=a), mock.patch.object(ti, "install") as install, \
                mock.patch.object(ti, "treehouse_source", return_value=("v3.0.0", "x")), \
                mock.patch.object(ti.os, "geteuid", return_value=0), mock.patch.object(ti.os.path, "isdir", return_value=True), \
                mock.patch.object(ti, "list_disks") as disks, mock.patch.object(ti.screen, "show"), mock.patch("builtins.print"):
            for word in ("", "y", "erase"):
                with mock.patch("builtins.input", return_value=word):
                    self.assertEqual(ti.main(), 0)
            # the name now belongs to another drive (something was plugged in or out)
            disks.return_value = [disk("sda", serial="another")]
            with mock.patch("builtins.input", return_value="ERASE"), self.assertRaises(ti.Failed):
                ti.main()
        install.assert_not_called()


class Unattended(unittest.TestCase):
    def pick(self, disks, taken=(), empty=(), want=None):
        d, why = ti.auto_disk(ti.pick_disks({"blockdevices": disks}, set()), lambda d: d["name"] in taken,
                              lambda d: d["name"] not in empty, want)
        return d["name"] if d else why

    def test_the_only_drive_must_also_be_blank(self):
        usb, small = disk("sdc", tran="usb"), disk("sdd", size=10**9)
        sole = [usb, disk("nvme0n1", tran="nvme")]
        self.assertEqual(self.pick(sole), "which")
        self.assertEqual(self.pick(sole, empty={"nvme0n1"}), "nvme0n1")
        self.assertEqual(self.pick([usb, small]), "no drive")

    def test_several_drives_only_an_empty_one(self):
        a, b, nvme = disk("sda", hctl="4:0:0:0"), disk("sdb", hctl="0:0:0:0"), disk("nvme0n1", tran="nvme")
        self.assertEqual(self.pick([nvme, a, b]), "which")
        self.assertEqual(self.pick([nvme, a, b], empty={"nvme0n1"}), "nvme0n1")
        self.assertEqual(self.pick([nvme, a, b], empty={"nvme0n1", "sda", "sdb"}), "sdb")       # by SATA port
        # a second drive that is too small, or of a kind that isn't used, still makes "the only drive" a guess
        self.assertEqual(self.pick([a, disk("sdd", size=10**9)]), "which")
        self.assertEqual(self.pick([a, disk("mmcblk0", tran="mmc")]), "which")

    def test_the_drive_the_plan_named(self):
        a, b = disk("sda", serial="S5Y1234", model="Samsung SSD 870"), disk("sdb", serial="WD-9876")
        self.assertEqual(self.pick([a, b], want={"model": "samsung  ssd 870", "serial_end": "1234"}), "sda")
        for want in ({"serial_end": "0000"}, {"model": "WDC", "serial_end": "1234"}, {"model": "SSD", "serial_end": "1234"}):
            self.assertEqual(self.pick([a, b], empty={"sda", "sdb"}, want=want), "not here")
            self.assertEqual(self.pick([a], want=want), "not here")
        self.assertEqual(self.pick([a, disk("sdb", serial="X1234")], want={"serial_end": "1234"}), "not here")      # two of them
        self.assertEqual(self.pick([a, b], taken={"sdb"}, want={"serial_end": "1234"}), "treehouse")

    def test_a_second_matching_drive_arrives_during_signin(self):
        target = disk("sda", serial="AB1234")
        with mock.patch.object(ti, "list_disks", return_value=[target, disk("sdb", serial="CD1234")]), \
                mock.patch.object(ti, "holds_treehouse", return_value=False), self.assertRaises(ti.Failed):
            ti.same_drive_alone({"disk": target, "drive": {"serial_end": "1234"}})

    def test_unreadable_inventory_or_new_partitions_stop_an_unattended_erase(self):
        target = disk("sda", serial="AB1234")
        with mock.patch.object(ti, "sh", return_value=mock.Mock(returncode=1, stdout="")), \
                mock.patch.object(ti.os, "makedirs"), self.assertRaises(ti.Failed):
            ti.on_drive(target)
        with mock.patch.object(ti, "list_disks", return_value=[{**target, "children": [{"fstype": "ext4"}]}]), \
                mock.patch.object(ti, "holds_treehouse", return_value=False), self.assertRaises(ti.Failed):
            ti.same_drive_alone({"disk": target})

    def test_network_recovery_is_followed_by_a_final_disk_check(self):
        disk_before = disk("sda", serial="AB1234")
        disk_after = {**disk_before, "rm": True}
        a = {"password": "", "disk": disk_before, "drive": {"serial_end": "1234"}, "join": "", "net": None}
        with mock.patch.object(ti, "list_disks", side_effect=[[disk_before], [disk_after]]), \
                mock.patch.object(ti, "holds_treehouse", return_value=False), mock.patch.object(ti, "connect_alone") as reconnect, \
                mock.patch.object(ti, "partition") as erase, self.assertRaises(ti.Failed) as failed:
            ti.install(a, "test")
        self.assertEqual(failed.exception.code, "TH-33")
        reconnect.assert_called_once_with(None)
        erase.assert_not_called()

    def test_never_a_computer_with_treehouse(self):
        self.assertEqual(self.pick([disk("sda"), disk("sdb")], taken={"sdb"}, empty={"sda"}), "treehouse")

    def test_a_drive_without_partitions_can_still_hold_data(self):
        with tempfile.NamedTemporaryFile() as f:
            f.truncate(64 << 20)
            d = disk("x", size=64 << 20)
            real = open
            with mock.patch("builtins.open", lambda p, *a: real(f.name if p == "/dev/x" else p, *a)):
                self.assertFalse(ti.holds_data(d))
                self.assertTrue(ti.holds_data(dict(d, size=(64 << 20) + 1)))  # short read
                f.seek((22 << 20) + 137)  # outside the old samples
                f.write(b"someone's files")
                f.flush()
                self.assertTrue(ti.holds_data(d))
                self.assertNotIn("empty", ti.on_it(d))          # nobody erases it because the screen says so
        self.assertTrue(ti.holds_data(disk("gone")))            # can't be read
        with mock.patch.object(ti, "on_drive", return_value="unfinished"):
            self.assertTrue(ti.holds_data(disk("sda", children=[{"fstype": "ext4"}])))

    def alone(self, disks, taken=False, install=None, notes=None, holds=False, entry="0004", typed=None, esp=True, cleared=True):
        """(installations, last system command, codes shown)"""
        a = {"host": "oakbox", "owner": "ada", "join": "", "tailscale": False, "net": None, "zone": "UTC"}
        codes, order, wrote = [], [], []
        with mock.patch.object(ti, "list_disks", side_effect=disks), mock.patch.object(ti, "install", side_effect=install) as ins, \
                mock.patch.object(ti, "holds_treehouse", return_value=taken), mock.patch.object(ti, "connect_alone") as connect, \
                mock.patch.object(ti, "holds_data", return_value=holds), mock.patch.object(ti, "on_it", return_value="ext4"), mock.patch.object(ti, "stick_answers", return_value=notes or {}), \
                mock.patch.object(ti, "write_answers", side_effect=lambda d: wrote.append(d) or cleared), \
                mock.patch.object(ti, "boot_entry", return_value=entry), mock.patch.object(ti, "esp_of", return_value=esp), \
                mock.patch.dict(os.environ), \
                mock.patch.object(ti.screen, "show", side_effect=lambda code, **kw: codes.append(code)), \
                mock.patch.object(ti, "treehouse_source", return_value=("v3", "x")), mock.patch.object(ti.time, "sleep"), \
                mock.patch.object(ti, "sh", side_effect=lambda c, **k: order.append(c) or mock.Mock(returncode=0, stdout="BootOrder: 0001,0004\n")), \
                mock.patch("builtins.print"), mock.patch.object(ti.subprocess, "run") as run, \
                mock.patch("builtins.input", side_effect=typed or AssertionError("it asked")):
            try:
                ti.alone(a)
            except ti.Failed:
                return ins.call_count, None, codes
        self.boot, self.wrote, self.connections = [c for c in order if c[0] == "efibootmgr"], wrote, connect.call_count
        return ins.call_count, run.call_args[0][0][1], codes

    def test_it_never_asks(self):
        d = [disk("sda", serial="1")]
        n, did, codes = self.alone([[], [], d, d])                                                  # a drive that comes late
        self.assertEqual((n, did, codes[0], codes[-1]), (1, "reboot", "TH-13", "TH-23"))
        self.assertEqual(list(self.wrote[-1]), ["used"])                                            # no secret stays on the stick
        n, did, codes = self.alone([d] * 4, install=[ti.Failed("x"), None])
        self.assertEqual((n, did, codes.count("TH-26")), (2, "reboot", 1))
        self.assertEqual(self.connections, 2)
        self.assertEqual(self.alone([d] * 2, cleared=False)[2][-1], "TH-28")
        self.assertEqual(self.alone([d] * 4, install=ti.Failed("x"))[:2], (3, None))
        self.assertEqual(self.alone([d] + [[disk("sda", serial="2")]] * 3)[:2], (0, None))          # another drive: not erased

    def test_a_guess_could_erase_the_wrong_drive_so_somebody_picks(self):
        two = [disk("sda", serial="1"), disk("sdb", serial="2")]
        n, _did, codes = self.alone([two] * 9, holds=True, typed=["2", "yes", "2", "ERASE"])
        self.assertEqual((n, codes[0], "TH-15" in codes), (1, "TH-14", False))
        self.addCleanup(setattr, ti.screen, "photographed", False)
        with self.assertRaises(EOFError):                                                           # nobody there: nothing happens
            self.alone([two] * 9, holds=True, typed=EOFError)

    def test_a_finished_machine_is_started_from_its_own_drive(self):
        d, now = [[disk("sda", serial="1")]] * 3, ti.time.time()
        self.assertEqual(self.alone(d, taken=True), (0, "reboot", ["TH-24"]))
        self.assertEqual(self.boot, [["efibootmgr", "-q", "-n", "0004"]])
        # the firmware came back to the stick: this drive first from now on, then a person is needed
        self.assertEqual(self.alone(d, taken=True, notes={"handed": [now - 90]}), (0, "reboot", ["TH-24"]))
        self.assertIn(["efibootmgr", "-q", "-o", "0004,0001"], self.boot)
        self.assertEqual(self.alone(d, taken=True, notes={"handed": [now - 180, now - 90]})[2], ["TH-25"])
        self.assertEqual(self.alone(d, taken=True, entry="")[2], ["TH-25"])
        self.assertEqual(self.alone(d, taken=True, esp=None), (0, "reboot", ["TH-19"]))        # a copy that can't start
        self.assertEqual(self.alone(d, taken=True, notes={"handed": [now - 9e4, now - 8e4]})[2], ["TH-24"])    # restarts days apart

    def test_unidentified_or_duplicate_drive_is_never_erased(self):
        d = disk("sda", serial="duplicate")
        for drives in ([disk("sda")], [d, {**d, "name": "sdb"}]):
            with mock.patch.object(ti, "list_disks", return_value=drives), mock.patch.object(ti, "sh"), self.assertRaises(ti.Failed):
                ti.same_drive_alone({"disk": drives[0]})

    def test_join_checks_before_partition_and_never_falls_back_to_primary(self):
        a = {"join": "birchbox", "host": "oakbox", "authkey": "one-use"}
        with mock.patch.object(ti, "partition") as erase, mock.patch.object(ti, "tailscale_key") as signin, \
                mock.patch.object(ti.setup, "boxes_line") as peers, mock.patch("builtins.print"), mock.patch.object(ti.screen, "show"):
            signin.return_value = False
            with self.assertRaises(ti.Failed):
                ti.install(a, "test")
            signin.return_value = True
            peers.return_value = ("", ["birchbox"])
            with self.assertRaises(ti.Failed):
                ti.install(a, "test")
            erase.assert_not_called()
            peers.return_value = ("birchbox=100.64.0.1 oakbox=100.64.0.2", [])
            self.assertEqual(ti.linked(a), {"BOX_ROLE": "secondary", "SHARE_SETTINGS": "on", "JOIN_MODE": "closed",
                                            "BOXES": peers.return_value[0]})

    def test_a_code_is_tried_before_anything_is_erased(self):
        code = ti.join_module().new_code("100.64.0.1")
        a = {"join": "", "join_code": code, "host": "oakbox", "authkey": "one-use", "password": ""}
        with mock.patch.object(ti, "partition") as erase, mock.patch.object(ti, "tailscale_key", return_value=True), \
                mock.patch.object(ti, "try_code", return_value=(False, "this code has expired")), mock.patch("builtins.print"):
            with self.assertRaises(ti.Failed) as e:
                ti.install(a, "test")
        self.assertIn("this code has expired", str(e.exception))
        erase.assert_not_called()
        # neither the main machine's name nor an address from Tailscale: those come with its answer
        self.assertEqual(ti.linked(a), {"BOX_ROLE": "secondary", "SHARE_SETTINGS": "on", "JOIN_MODE": "closed"})

    def test_blank_check_must_finish_with_a_valid_code(self):
        a = {"join": "", "join_code": "test", "host": "oakbox", "authkey": "one-use", "password": "",
             "disk": disk("sda", serial="1234"), "net": None}
        with mock.patch.object(ti, "partition") as erase, mock.patch.object(ti, "tailscale_key", return_value=True), \
                mock.patch.object(ti, "same_drive_alone"), mock.patch.object(ti, "connect_alone"), mock.patch.object(ti, "holds_data", return_value=False), \
                mock.patch.object(ti, "try_code", side_effect=[(True, "oakbox"), (False, "expired")]):
            with self.assertRaisesRegex(ti.Failed, "expired"):
                ti.install(a, "test")
            erase.assert_not_called()

    def test_unattended_join_needs_a_positive_answer_before_erasing(self):
        a = {"join": "", "join_code": ti.join_module().new_code("100.64.0.1"), "host": "oakbox",
             "authkey": "one-use", "password": ""}
        with mock.patch.object(ti, "partition") as erase, mock.patch.object(ti, "tailscale_key", return_value=True), \
                mock.patch.object(ti, "try_code", return_value=(None, "offline")):
            with self.assertRaisesRegex(ti.Failed, "offline"):
                ti.install(a, "test")
            erase.assert_not_called()

    def test_join_code_moves_privately_from_the_plan_to_the_installer(self):
        import test_stick
        stick = test_stick.Plan()
        stick.setUp()
        self.addCleanup(stick.doCleanups)
        code = ti.join_module().new_code("100.64.0.1")
        secret, key = [os.path.join(stick.d, name) for name in ("join", "ts")]
        with open(secret, "w") as f:
            json.dump({"code": code}, f)
        with open(key, "w") as f:
            f.write("tskey-" + "auth-kABC1CNTRL-abcDEF123")
        os.chmod(secret, 0o600)
        os.chmod(key, 0o600)
        test_stick.ts.keep("wifi-password", "sample password")
        args = ["--join-code-file", secret, "--authkey-file", key, "--wifi", "Test net"]
        text = stick.plan(*args)
        with open(os.path.join(stick.d, "work", "plan.json")) as f:
            plan = json.load(f)
        self.assertNotIn(code.replace("-", ""), (text + json.dumps(plan)).replace("-", ""))
        self.assertNotIn("sample password", text + json.dumps(plan))
        personalized = os.path.join(stick.d, "with-answers.iso")
        output = stick.run_("file", "--image", stick.image, "--out", personalized, "--host", "oakbox", "--owner", "ada",
                            "--keys", stick.keys, "--zone", "Europe/Berlin", *args)
        self.assertIn("Keep it private", output)
        self.assertNotIn("sample password", output)
        with open(personalized, "rb") as f:
            def read_at(offset, n):
                f.seek(offset)
                return f.read(n)
            answers = json.loads(read_at(*ti.stick.answers_place(read_at)))
        self.assertEqual(answers, test_stick.ts.full_answers(plan))
        # The installer checks the image's zone files. CI hosts need not have /etc/zoneinfo.
        zones = os.path.join(stick.d, "zoneinfo")
        os.makedirs(os.path.join(zones, "Europe"))
        with mock.patch.dict(os.environ, TREEHOUSE_ZONEINFO=zones), mock.patch.object(ti, "stick_answers", return_value=answers):
            with self.assertRaisesRegex(ti.Failed, "time zone"):
                ti.auto_answers()
            with open(os.path.join(zones, "Europe", "Berlin"), "xb"):
                pass
            self.assertEqual(ti.auto_answers()["join_code"], code.replace("-", ""))
            self.assertEqual(ti.auto_answers()["net"], {"name": "Test net", "password": "sample password"})
        with open(secret, "w") as f:
            f.write(ti.join_module().new_code("100.64.0.1"))
        with self.assertRaises(test_stick.ts.Stop):
            test_stick.ts.full_answers(plan)
        with self.assertRaises(test_stick.ts.Stop):
            stick.plan(*args, "--join", "birchbox")

    def test_what_the_main_machine_says_to_a_code(self):
        a = {"join_code": ti.join_module().new_code("100.64.0.1"), "host": "oakbox"}
        me = {"Self": {"TailscaleIPs": ["fd7a::2", "100.64.0.2"]}}
        for answer, want in ((({"ok": True, "main": "birchbox"}, ""), (True, "birchbox")),
                             (({"ok": False, "error": "this code was cancelled"}, ""), (False, "this code was cancelled")),
                             ((None, "it doesn't accept this code for this machine's name"), (False, "it doesn't accept this code for this machine's name")),
                             ((None, "it doesn't answer"), (None, "it doesn't answer"))):
            with mock.patch.object(ti, "tailscale_state", return_value=me), mock.patch.object(ti.join_module(), "ask", return_value=answer) as ask:
                self.assertEqual(ti.try_code(a), want)
            self.assertEqual(ask.call_args[0], ("check", a["join_code"], "oakbox", "100.64.0.2"))

    def test_the_code_on_the_drive(self):
        code = ti.join_module().new_code("100.64.0.1")
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ti, "MNT", d):
            ti.write_join({"join_code": "", "host": "oakbox"})
            self.assertEqual(os.listdir(d), [])
            ti.write_join({"join_code": code.lower(), "host": "oakbox"})
            path = os.path.join(d, "etc/sharedbox/fed/join.json")
            self.assertEqual((os.stat(path).st_mode & 0o777, os.stat(os.path.dirname(path)).st_mode & 0o777), (0o600, 0o700))
            with open(path) as f:
                doc = ti.json.load(f)
        self.assertEqual((doc["name"], doc["code"]), ("oakbox", code.replace("-", "")))

    def test_shared_settings_come_along(self):
        a = {"owner": "ada", "keys": [], "nopasswd": True, "wifi": None}
        off = ti.setup.treehouse_nix(ti.facts({**a, "settings": {"TUNE_CPU_MITIGATIONS": "off"}}, []))
        self.assertIn("machine.cpuMitigations = false;", off)
        self.assertNotIn("cpuMitigations", ti.setup.treehouse_nix(ti.facts(a, [])))
        self.assertEqual(ti.conf_text("TASKS_MAX=2048\nX=1\n", {"TASKS_MAX": "8192"}), "X=1\nTASKS_MAX=8192\n")

    def looked_at(self, parts):
        """parts: [(filesystem, files on it or None when it can't be mounted)]"""
        now = {}

        def sh(cmd, **kw):
            r = mock.Mock(returncode=0, stdout="")
            if cmd[0] == "lsblk":
                r.stdout = "\n".join(f"/dev/sda{i} {fs}" for i, (fs, _f) in enumerate(parts))
            elif cmd[0] == "mount":
                now["files"] = parts[int(cmd[-2][-1])][1]
                r.returncode = 1 if now["files"] is None else 0
            return r

        def there(p):
            return any(f == p.removeprefix("/run/treehouse-look/") for f in now["files"])

        def match(pattern):
            import fnmatch
            pat = pattern.removeprefix("/run/treehouse-look/")
            return [f for f in now["files"] if fnmatch.fnmatchcase(f, pat) and f.count("/") == pat.count("/")]
        with mock.patch.object(ti, "sh", sh), mock.patch.object(ti.os, "makedirs"), \
                mock.patch.object(ti.os.path, "exists", there), mock.patch.object(ti.glob, "glob", match):
            return ti.holds_treehouse({"name": "sda"})

    def test_a_treehouse_it_cannot_look_into_is_left_alone(self):
        esp, other = ("vfat", ["loader/entries/nixos-generation-3.conf"]), ("vfat", ["EFI/Microsoft/Boot/bootmgfw.efi"])
        self.assertTrue(self.looked_at([other, ("ext4", ["etc/sharedbox"])]))
        self.assertTrue(self.looked_at([esp, ("btrfs", ["root/etc/nixos/treehouse.nix"])]))        # a subvolume
        self.assertTrue(self.looked_at([esp, ("crypto_LUKS", None)]))
        self.assertTrue(self.looked_at([esp, ("zfs_member", None)]))
        self.assertTrue(self.looked_at([esp, ("ext4", None)]))                                      # damaged
        # what the stick is for: other systems, encrypted or not, and a plain NixOS
        self.assertFalse(self.looked_at([other, ("crypto_LUKS", None)]))
        self.assertFalse(self.looked_at([other, ("ntfs", None)]))
        self.assertFalse(self.looked_at([esp, ("ext4", ["etc/nixos/configuration.nix"])]))
        self.assertFalse(self.looked_at([esp, ("ext4", [ti.UNFINISHED, "etc/sharedbox"])]))         # cut off half way

    def test_answers_without_a_way_in_are_refused(self):
        good = {"host": "oakbox", "owner": "ada", "keys": [KEY], "zone": "UTC"}
        with mock.patch("builtins.open"), mock.patch.object(ti, "check_zone", return_value=None):
            with mock.patch.object(ti.json, "load", return_value=good):
                self.assertEqual((ti.auto_answers()["host"], ti.auto_answers()["keys"]), ("oakbox", [KEY]))
            with mock.patch.object(ti.json, "load", return_value={"used": 1}):      # a stick that did its work asks
                self.assertIsNone(ti.auto_answers())
            for bad in ({**good, "keys": []}, {**good, "owner": "root"}, {**good, "others": ["a b"]},
                        {**good, "wifi": {"name": "incomplete"}}, {**good, "wifi": {"name": "x", "password": None}},
                        {**good, "wifi": []},
                        {**good, "settings": {"X": "1\nADMIN_USERS=eve"}}):
                with mock.patch.object(ti.json, "load", return_value=bad), self.assertRaises(ti.Failed):
                    ti.auto_answers()
        self.assertIsNone(ti.auto_answers())


class Written(unittest.TestCase):
    def test_wifi(self):
        conf = ti.wifi_conf('Ada\'s "net": 5', 'pa"ss\\ word')
        self.assertIn("ssid=" + 'Ada\'s "net": 5'.encode().hex(), conf)
        self.assertIn('psk="pa"ss\\ word"', conf)      # wpa_supplicant reads up to the last quote, no escapes
        self.assertIn("key_mgmt=NONE", ti.wifi_conf("open", ""))
        self.assertIn("psk=" + "a1" * 32 + "\n", ti.wifi_conf("x", "a1" * 32))     # the key itself, not a password: no quotes
        self.assertEqual(ti.nmcli_fields(r"a\:b\\c:70"), ["a:b\\c", "70"])

    def test_the_network_of_the_plan_goes_along_at_a_cable_too(self):
        with mock.patch.object(ti, "online", return_value=True):
            self.assertIn("psk=", ti.connect_alone({"name": "Home net", "password": "eight888"}))
            self.assertIsNone(ti.connect_alone(None))

    def test_a_late_adapter_then_a_timeout_then_a_working_replacement(self):
        wifi = {"name": "Test: café", "password": " spaces\\stay "}
        detected = iter(["eth0:ethernet\n", "eth0:ethernet\nwl0:wifi\nwl1:wifi\n"])
        attempts = []

        def sh(cmd, timeout, env):
            self.assertNotIn(wifi["password"], str(cmd))
            self.assertNotIn(wifi["name"], str(cmd))
            self.assertGreater(timeout, 0)
            if cmd[-2:] == ["device", "status"]:
                return mock.Mock(stdout=next(detected))
            if "up" in cmd:
                attempts.append(cmd[-1])
                if cmd[-1] == "wl0":
                    raise ti.subprocess.TimeoutExpired(cmd, timeout)
            return mock.Mock(returncode=0)

        with tempfile.TemporaryDirectory() as d, mock.patch.object(ti, "NM_PROFILES", d), \
                mock.patch.object(ti, "sh", side_effect=sh), mock.patch.object(ti.time, "sleep"), \
                mock.patch.object(ti, "online", side_effect=[False] * 10 + [True]), mock.patch.object(ti.screen, "show") as show:
            conf = ti.connect_alone(wifi)
            show.assert_called_once_with("TH-12")
            self.assertEqual(attempts, ["wl0", "wl1"])
            name, = os.listdir(d)
            with open(os.path.join(d, name)) as f:
                self.assertEqual(os.fstat(f.fileno()).st_mode & 0o777, 0o600)
                profile = f.read()
            self.assertIn(r"psk=\sspaces\\stay\s", profile)
            self.assertIn("ssid=" + "".join(f"{b};" for b in wifi["name"].encode()), profile)
            self.assertIn("key-mgmt=wpa-psk", profile)
            self.assertIn(wifi["password"], conf)
            for binding in ("wl0", "wl1", "interface-name", "mac-address"):
                self.assertNotIn(binding, conf + profile)

    def test_failed_wifi_cleans_up_its_own_profile_and_a_cable_can_take_over(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ti, "NM_PROFILES", d), \
                mock.patch.object(ti, "sh", return_value=mock.Mock(stdout="wl0:wifi\n", returncode=0)) as sh, \
                mock.patch.object(ti.time, "sleep"), mock.patch.object(ti.screen, "show"), \
                mock.patch.object(ti, "online", side_effect=[False] * 6 + [True]):
            conf = ti.connect_alone({"name": "Guest", "password": ""})
            self.assertIn("key_mgmt=NONE", conf)
            self.assertEqual(os.listdir(d), [])
            self.assertEqual(sh.call_args.args[0][-4:-1], ["connection", "delete", "uuid"])

    def test_wifi_settings_stay_local_on_a_fresh_or_joining_machine(self):
        for join in ("", "birchbox"):
            wifi = ti.wifi_conf("Test net", "test only")
            answers = {"host": "oakbox", "owner": "ada", "keys": [KEY], "zone": "UTC",
                       "join": join, "nopasswd": False, "wifi": wifi}
            with tempfile.TemporaryDirectory() as d, mock.patch.object(ti, "MNT", d), mock.patch.object(ti, "run") as run, \
                    mock.patch.object(ti.setup, "unmounted_disks", return_value=[]):
                ti.write_config(answers, "test", "26.11")
                directory = os.path.join(d, "etc/sharedbox/wifi")
                self.assertEqual(os.stat(directory).st_mode & 0o777, 0o700)
                with open(os.path.join(directory, "wpa_supplicant.conf")) as f:
                    self.assertEqual(os.fstat(f.fileno()).st_mode & 0o777, 0o600)
                    self.assertEqual(f.read(), wifi)
                self.assertNotIn("test only", str(run.call_args_list))
                for name in os.listdir(os.path.join(d, "etc/nixos")):
                    with open(os.path.join(d, "etc/nixos", name)) as f:
                        self.assertNotIn("test only", f.read())

    def test_treehouse_nix(self):
        a = {"owner": "ada", "host": "oakbox", "join": "birchbox", "keys": [], "nopasswd": True, "wifi": "x"}
        text = ti.setup.treehouse_nix(ti.facts(a, []))
        for line in ('owner = "ada";', "network.enable = true;", "network.wifi = true;", "machine.sshPasswords = true;",
                     "recovery.generations = 10;"):
            self.assertIn(line, text)
        self.assertNotIn("wifi", ti.setup.treehouse_nix(ti.facts({**a, "wifi": None}, [])))

    def test_linked_machines_have_addresses(self):
        st = {"Self": {"TailscaleIPs": ["100.64.0.2", "fd7a::2"]}, "Peer": {
            "k": {"HostName": "Birchbox", "DNSName": "birchbox.example.ts.net.", "TailscaleIPs": ["100.64.0.1", "fd7a::1"]}}}
        with mock.patch.object(ti.setup, "sh") as sh:
            sh.return_value.stdout = ti.json.dumps(st)
            line, unknown = ti.setup.boxes_line(["birchbox", "cedarbox"], "oakbox")
        self.assertEqual((line, unknown), ("birchbox=100.64.0.1 oakbox=100.64.0.2", ["cedarbox"]))
        self.assertEqual(sb.boxes({"BOXES": line}), {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"})

    def test_the_owner_is_the_admin(self):
        with open(os.path.join(os.path.dirname(TOOL), "..", "..", "etc", "sharedbox.conf")) as f:
            text = ti.conf_text(f.read(), {"ADMIN_USERS": "ada", **ti.linked({"join": ""})})
        self.assertEqual([x for x in text.splitlines() if x.startswith("ADMIN_USERS=")], ["ADMIN_USERS=ada"])
        self.assertIn("BOX_ROLE=primary", text)

    def test_names(self):
        self.assertIsNone(ti.check_owner("ada"))
        for bad in ("Ada", "root", "sharedbox", "1a", "a b", "a-", "", 'a"'):
            self.assertTrue(ti.check_owner(bad), bad)
        self.assertTrue(ti.check_zone("../../etc/passwd"))

    def test_a_code_or_a_name(self):
        code = ti.join_module().new_code("100.64.0.1")
        self.assertEqual(ti.split_join({"join": code}), {"join": "", "join_code": code})
        self.assertEqual(ti.split_join({"join": "birchbox"}), {"join": "birchbox"})
        self.assertIsNone(ti.check_join(code))
        self.assertIn("typing mistake", ti.check_join(code[:-1]))
        self.assertTrue(ti.check_join("Birch Box"))

    def test_keys(self):
        self.assertEqual(ti.parse_keys(f"{KEY}\nNot Found\nssh-rsa AAAA ${{x}}\n"), [KEY])


class Clock(unittest.TestCase):
    def test_a_clock_that_is_years_behind_is_not_no_internet(self):
        answers = [mock.Mock(returncode=60, stdout=""), mock.Mock(returncode=0, stdout="HTTP/1.1 200 OK\r\nDate: Fri, 01 Jan 2027 10:00:00 GMT\r\n"),
                   mock.Mock(returncode=0, stdout="")]
        with mock.patch.object(ti, "sh", side_effect=answers) as sh, mock.patch.object(ti.time, "clock_settime") as clock, \
                mock.patch.object(ti.time, "time", return_value=1.0e9), mock.patch.object(ti, "log"):
            self.assertTrue(ti.online())
        clock.assert_called_once_with(ti.time.CLOCK_REALTIME, 1798797600.0)
        self.assertEqual(sh.call_count, 3)
        with mock.patch.object(ti.time, "clock_settime") as clock:
            for bad in ("", "Date: soon", "Date: Thu, 01 Jan 1970 00:00:00 GMT"):
                self.assertFalse(ti.set_clock(bad))
            clock.assert_not_called()


class Release(unittest.TestCase):
    def test_newest_stable(self):
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        text = "\n".join([f"{a}\trefs/tags/nixos-v3.0.9", f"{b}\trefs/tags/nixos-v3.0.10", f"{c}\trefs/tags/nixos-v3.0.10^{{}}",
                          f"{a}\trefs/tags/nixos-v3.1.0-nightly.20260101.1", f"{a}\trefs/tags/v9.0.0"])
        self.assertEqual(ti.newest_release(text), ("nixos-v3.0.10", c))
        self.assertIsNone(ti.newest_release(""))
        gone = f"\n{a}\trefs/tags/nixos-v3.0.10-withdrawn\n%s\trefs/tags/nixos-v3.0.10-withdrawn^{{}}"
        self.assertEqual(ti.newest_release(text + gone % c), ("nixos-v3.0.9", a))
        self.assertEqual(ti.newest_release(text + gone % b), ("nixos-v3.0.10", c))      # not the release's commit


if __name__ == "__main__":
    unittest.main()
