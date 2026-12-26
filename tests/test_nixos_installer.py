"""The USB installer's decisions (nix/tools/treehouse-install, docs/nixos.md 2.1): which drives it offers, what it
writes for the installed system, which release it takes. The install itself is rehearsed in a VM."""
import importlib.machinery
import importlib.util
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
        self.assertIn('ext4 "photos"', ti.contents(disk("sda", children=[{"fstype": "ext4", "label": "photos"}])))

    def test_partition_names(self):
        self.assertEqual(ti.part("sda", 2), "/dev/sda2")
        self.assertEqual(ti.part("nvme0n1", 2), "/dev/nvme0n1p2")

    def test_nothing_is_written_without_the_word(self):
        a = {"disk": disk("sda"), "host": "birchbox", "owner": "ada"}
        with mock.patch.object(ti, "questions", return_value=a), mock.patch.object(ti, "install") as install, \
                mock.patch.object(ti, "treehouse_source", return_value=("v3.0.0", "x")), \
                mock.patch.object(ti.os, "geteuid", return_value=0), mock.patch.object(ti.os.path, "isdir", return_value=True), \
                mock.patch.object(ti, "list_disks") as disks, mock.patch("builtins.print"):
            for word in ("", "y", "erase"):
                with mock.patch("builtins.input", return_value=word):
                    self.assertEqual(ti.main(), 0)
            # the name now belongs to another drive (something was plugged in or out)
            disks.return_value = [disk("sda", serial="another")]
            with mock.patch("builtins.input", return_value="ERASE"), self.assertRaises(ti.Failed):
                ti.main()
        install.assert_not_called()


class Unattended(unittest.TestCase):
    def pick(self, disks, taken=()):
        d, why = ti.auto_disk(ti.pick_disks({"blockdevices": disks}, set()), lambda d: d["name"] in taken)
        return d["name"] if d else why

    def test_the_first_drive_full_or_not(self):
        full = {"children": [{"fstype": "ntfs"}]}
        nvme, usb = disk("nvme0n1", tran="nvme"), disk("sdc", tran="usb")
        self.assertEqual(self.pick([nvme, disk("sda", hctl="4:0:0:0"), disk("sdb", hctl="0:0:0:0", **full)]), "sdb")
        self.assertEqual(self.pick([disk("sda", hctl="10:0:0:0"), disk("sdb", hctl="2:0:0:0")]), "sdb")
        self.assertEqual(self.pick([usb, nvme]), "nvme0n1")
        self.assertEqual(self.pick([usb, disk("sdd", size=10**9)]), "no drive")

    def test_never_a_computer_with_treehouse(self):
        self.assertEqual(self.pick([disk("sda"), disk("sdb")], taken={"sdb"}), "treehouse")

    def alone(self, disks, taken=False, install=None):
        a = {"host": "oakbox", "owner": "ada", "join": "", "tailscale": False, "net": None}
        with mock.patch.object(ti, "list_disks", side_effect=disks), mock.patch.object(ti, "install", side_effect=install) as ins, \
                mock.patch.object(ti, "holds_treehouse", return_value=taken), mock.patch.object(ti, "connect_alone"), \
                mock.patch.object(ti, "treehouse_source", return_value=("v3", "x")), mock.patch.object(ti.time, "sleep"), \
                mock.patch.object(ti, "sh"), mock.patch.object(ti, "start_from_drive"), mock.patch("builtins.print"), \
                mock.patch.object(ti.subprocess, "run") as run, \
                mock.patch("builtins.input", side_effect=AssertionError("it asked")):
            try:
                ti.alone(a)
            except ti.Failed:
                return ins.call_count, None
        return ins.call_count, run.call_args[0][0][1]

    def test_it_never_asks(self):
        d = [disk("sda", serial="1")]
        self.assertEqual(self.alone([[], [], d, d]), (1, "reboot"))                                 # a drive that comes late
        self.assertEqual(self.alone([d], taken=True), (0, "poweroff"))
        self.assertEqual(self.alone([d] * 4, install=[ti.Failed("x"), None]), (2, "reboot"))
        self.assertEqual(self.alone([d] * 4, install=ti.Failed("x")), (3, None))
        self.assertEqual(self.alone([d] + [[disk("sda", serial="2")]] * 3), (0, None))              # another drive: not erased

    def test_unidentified_or_duplicate_drive_is_never_erased(self):
        d = disk("sda", serial="duplicate")
        for drives in ([disk("sda")], [d, {**d, "name": "sdb"}]):
            with mock.patch.object(ti, "list_disks", return_value=drives), self.assertRaises(ti.Failed):
                ti.same_drive_alone({"disk": drives[0]})

    def test_join_checks_before_partition_and_never_falls_back_to_primary(self):
        a = {"join": "birchbox", "host": "oakbox", "authkey": "one-use"}
        with mock.patch.object(ti, "partition") as erase, mock.patch.object(ti, "tailscale_key") as signin, \
                mock.patch.object(ti.setup, "boxes_line") as peers, mock.patch("builtins.print"):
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
        good = {"host": "oakbox", "owner": "ada", "keys": ["ssh-ed25519 AAAA ada"]}
        with mock.patch("builtins.open"), mock.patch.object(ti, "check_zone", return_value=None):
            with mock.patch.object(ti.json, "load", return_value=good):
                self.assertEqual(ti.auto_answers()["host"], "oakbox")
            for bad in ({**good, "keys": []}, {**good, "owner": "root"}, {**good, "others": ["a b"]},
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
        self.assertEqual(ti.nmcli_fields(r"a\:b\\c:70"), ["a:b\\c", "70"])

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
        good = "ssh-ed25519 AAAAC3Nz+/= ada@laptop"
        self.assertEqual(ti.parse_keys(f"{good}\nNot Found\nssh-rsa AAAA ${{x}}\n"), [good])


class Release(unittest.TestCase):
    def test_newest_stable(self):
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        text = "\n".join([f"{a}\trefs/tags/nixos-v3.0.9", f"{b}\trefs/tags/nixos-v3.0.10", f"{c}\trefs/tags/nixos-v3.0.10^{{}}",
                          f"{a}\trefs/tags/nixos-v3.1.0-nightly.20260101.1", f"{a}\trefs/tags/v9.0.0"])
        self.assertEqual(ti.newest_release(text), ("nixos-v3.0.10", c))
        self.assertIsNone(ti.newest_release(""))


if __name__ == "__main__":
    unittest.main()
