"""treehouse-stick (nix/tools/treehouse-stick, docs/usb-stick.md): which drives it accepts on each system, that a go belongs to
one plan, that answers are checked before a stick is made, and that what is written is the image with the answers in it.
Real drives on macOS, Windows and Linux: .github/workflows/stick.yml."""
import base64
import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

TOOL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "nix", "tools", "treehouse-stick")


def load():
    sys.dont_write_bytecode = True
    loader = importlib.machinery.SourceFileLoader("treehouse_stick", TOOL)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("treehouse_stick", loader))
    loader.exec_module(mod)
    return mod


ts = load()


def key(note="ada@laptop", kind=b"ssh-ed25519", body=b"k" * 32):
    raw = len(kind).to_bytes(4, "big") + kind + len(body).to_bytes(4, "big") + body
    return f"{kind.decode()} {base64.b64encode(raw).decode()} {note}".strip()


def small_image(size=9 * (1 << 20), slot=70, slot_size=ts.ANSWERS_SIZE):
    """An ISO 9660 image as far as treehouse-stick reads one: a root folder with a few files, one of them for the answers."""
    img = bytearray(hashlib.sha256(b"x").digest() * (size // 32))
    img[0:32768] = b"\0" * 32768

    def record(name, sector, n, extra=b""):
        r = bytearray(33) + name + (b"" if len(name) % 2 else b"\0") + extra
        r[0], r[32] = len(r), len(name)
        r[2:6], r[10:14] = sector.to_bytes(4, "little"), n.to_bytes(4, "little")
        return bytes(r)
    pvd = bytearray(2048)
    pvd[:6] = b"\x01CD001"
    pvd[156:190] = record(b"\0", 20, 4096)
    folder = bytearray(4096)
    first = record(b"\0", 20, 4096) + record(b"\1", 20, 4096) + record(b"BOOT.;1", 30, 100)
    folder[:len(first)] = first
    rec = record(b"TREEHOUS.JSO;1", slot, slot_size, b"NM\x18\1\0treehouse-auto.json ")     # shortened name + the real one
    folder[2048:2048 + len(rec)] = rec                                                         # in the folder's second sector
    img[16 * 2048:17 * 2048], img[20 * 2048:22 * 2048] = pvd, folder
    img[slot * 2048:slot * 2048 + slot_size] = b"{}" + b" " * (slot_size - 2)
    return bytes(img)


def stick(**kw):
    return {"dev": "/dev/sdz", "model": "Acme Flash", "serial": "AB12", "size": 32 * 10**9, "usb": True, "removable": True, "readonly": False,
            "virtual": False, "system": False, "contents": ['exfat "PHOTOS"'], **kw}


class Case(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.d = d.name
        for p in (mock.patch.dict(os.environ, {"TREEHOUSE_STICK_DIR": os.path.join(self.d, "work")}), mock.patch.object(ts, "tailnet", return_value=[]),
                  mock.patch.object(ts, "password_step", return_value=""), mock.patch.object(ts, "eject", return_value=True)):
            p.start()
            self.addCleanup(p.stop)
        self.image, self.keys = os.path.join(self.d, "i.iso"), os.path.join(self.d, "k.pub")
        with open(self.image, "wb") as f:
            f.write(small_image())
        with open(self.keys, "w") as f:
            f.write(key() + "\n")

    def run_(self, *argv, drives=None):
        out = io.StringIO()
        with mock.patch.object(ts, "drives", return_value=[stick()] if drives is None else drives), contextlib.redirect_stdout(out):
            ts.main(list(argv))
        return out.getvalue()

    def plan(self, *more, **kw):
        args = ["plan", "--stick", "sdz", "--host", "oakbox", "--owner", "ada", "--keys", self.keys, "--zone", "Europe/Berlin",
                "--image", self.image, *more]
        return self.run_(*args, **kw)


class Drives(unittest.TestCase):
    def test_only_a_removable_usb_stick_nothing_uses(self):
        self.assertEqual(ts.why_not(stick()), "")
        for bad in ({"usb": False}, {"removable": False}, {"system": True}, {"readonly": True}, {"size": 0}, {"virtual": True, "usb": False}):
            self.assertTrue(ts.why_not(stick(**bad)), bad)
        self.assertTrue(ts.why_not(stick(size=10**9), 2 * 10**9))

    def test_the_tests_switch_never_allows_a_real_drive(self):
        with mock.patch.dict(os.environ, {"TREEHOUSE_STICK_TEST_DRIVE": "/dev/sdz"}):
            self.assertTrue(ts.why_not(stick(usb=False)))
            self.assertEqual(ts.why_not(stick(usb=False, virtual=True)), "")

    def test_linux(self):
        def disk(name, mount=None, **kw):
            return {"name": name, "path": "/dev/" + name, "type": "disk", "size": 32 * 10**9, "ro": False, "rm": True, "tran": "usb", "vendor": "Acme ",
                    "model": "Flash", "serial": "AB12", "children": [{"fstype": "vfat", "label": "PHOTOS", "mountpoint": mount}], **kw}
        for mount, ok in ((None, True), ("/media/ada/PHOTOS", True), ("/run/media/ada/X", True), ("/", False), ("/home", False), ("[SWAP]", False)):
            d, = ts.lsblk_drives({"blockdevices": [disk("sdb", mount)]})
            self.assertEqual(not ts.why_not(d), ok, mount)
        self.assertEqual((d["model"], d["contents"]), ("Acme Flash", ['vfat "PHOTOS"']))
        for other in (disk("sda", rm=False, tran="sata"), disk("sdc", rm=False)):
            self.assertTrue(ts.why_not(ts.lsblk_drives({"blockdevices": [other]})[0]))

    def test_macos(self):
        listing = {"AllDisksAndPartitions": [
            {"DeviceIdentifier": "disk0", "Partitions": [{"Content": "Apple_APFS"}]},
            {"DeviceIdentifier": "disk4", "Partitions": [{"Content": "Windows_FAT_32", "VolumeName": "PHOTOS", "MountPoint": "/Volumes/PHOTOS"}]}]}
        info = {"disk0": {"BusProtocol": "Apple Fabric", "Internal": True, "MediaName": "APPLE SSD", "TotalSize": 500 * 10**9, "WritableMedia": True},
                "disk4": {"BusProtocol": "USB", "Internal": False, "RemovableMedia": True, "MediaName": "Flash", "TotalSize": 32 * 10**9, "WritableMedia": True}}
        reg = [{"USB Serial Number": "HUB", "IORegistryEntryChildren": [
            {"USB Serial Number": "AB12", "IORegistryEntryChildren": [{"IORegistryEntryChildren": [{"BSD Name": "disk4"}]}]}, {"BSD Name": "disk9"}]}]
        inner, usb = ts.mac_drives(listing, info.get, ts.mac_serials(reg))
        self.assertTrue(ts.why_not(inner))
        self.assertEqual((ts.why_not(usb), usb["serial"], usb["dev"]), ("", "AB12", "/dev/disk4"))

    def test_windows(self):
        one = {"number": 3, "model": "Acme Flash", "serial": "AB12 ", "size": 32 * 10**9, "bus": "USB", "media": "Removable Media", "readonly": False,
               "system": False, "contents": 'FAT32 "PHOTOS" E'}
        d, = ts.win_drives(one)         # PowerShell gives one thing without a list
        self.assertEqual((ts.why_not(d), d["dev"], d["serial"]), ("", "\\\\.\\PhysicalDrive3", "AB12"))
        for bad in ({"bus": "NVMe"}, {"media": "External hard disk media"}, {"system": True}):
            self.assertTrue(ts.why_not(ts.win_drives([{**one, **bad}])[0]), bad)


class Answers(unittest.TestCase):
    good = {"host": "oakbox", "owner": "ada", "zone": "Europe/Berlin", "keys": [key()]}

    def test_checked_before_the_stick_is_made(self):
        self.assertIsNone(ts.problem_with(self.good))
        self.assertIsNone(ts.problem_with({**self.good, "wifi": {"name": "Home net", "password": "eight888"}}))
        for bad in ({"host": "Oak Box"}, {"owner": "root"}, {"zone": "Berlin time"}, {"keys": []}, {"keys": [key()[:40]]}, {"join": "oakbox"},
                    {"others": ["a b"]}, {"settings": {"X": "1\nADMIN_USERS=eve"}}, {"wifi": {"name": "Home net", "password": "seven77"}},
                    {"wifi": {"name": "", "password": ""}}, {"wifi": {"name": "x" * 33, "password": ""}}):
            self.assertTrue(ts.problem_with({**self.good, **bad}), bad)
        self.assertTrue(ts.check_zone("Europe/Berlni", {"Europe/Berlin"}))

    def test_keys(self):
        self.assertEqual(ts.ssh_key("  " + key('ada "x" ${y}') + "\n")[0], key("ada x y"))
        self.assertIn("private", ts.ssh_key("-----BEGIN OPENSSH PRIVATE " + "KEY-----")[1])
        self.assertTrue(ts.ssh_key("ssh-rsa " + key().split()[1])[1])           # the kind inside is another one
        self.assertIsNone(ts.check_authkey("tskey-" + "auth-kABC1CNTRL-abcDEF123"))
        for bad in ("tskey-" + "api-kABC-abc", "tskey-" + "client-k-a", "hunter2", ""):
            self.assertTrue(ts.check_authkey(bad), bad)


class Plan(Case):
    def test_empty_wifi_name_cannot_silently_make_a_cable_only_plan(self):
        ts.keep("wifi-password", "sample password")
        with self.assertRaisesRegex(ts.Stop, "Wi-Fi name"):
            self.plan("--wifi", "")
        self.assertFalse(ts.kept_json("plan.json"))
        out = os.path.join(self.d, "unused.iso")
        with self.assertRaisesRegex(ts.Stop, "Wi-Fi name"):
            self.run_("file", "--image", self.image, "--out", out, "--host", "oakbox", "--owner", "ada",
                      "--keys", self.keys, "--zone", "UTC", "--wifi", "")
        self.assertFalse(os.path.exists(out))

    def test_moving_an_adapter_needs_a_network_plan_for_each_machine(self):
        ts.keep("wifi-password", "sample password")
        first = json.loads(self.plan("--wifi", "Test net", "--json"))["plan"]
        self.assertIn("supported Wi-Fi adapter", first)
        self.assertIn("TH-12", first)
        self.assertIn("skips the Wi-Fi test", first)
        self.assertIn("through the restart", first)
        self.assertIn("another working connection", first)
        self.assertNotIn("sample password", first)
        self.assertEqual(ts.full_answers(ts.kept_json("plan.json"))["wifi"], {"name": "Test net", "password": "sample password"})

        ts.keep("tailscale-key", "tskey-" + "auth-kABC1CNTRL-abcDEF123")
        second = self.plan("--host", "birchbox", "--join", "oakbox")
        self.assertIn("No Wi-Fi details", second)
        self.assertIn("network cable", second)
        self.assertNotIn("Test net", second)
        self.assertNotIn("Wi-Fi adapter", second)
        self.assertIsNone(ts.full_answers(ts.kept_json("plan.json"))["wifi"])

    def test_open_wifi_never_inherits_a_saved_password(self):
        ts.keep("wifi-password", "saved for a different network")
        text = self.plan("--wifi", "Guest", "--wifi-open")
        self.assertIn("open, no password", text)
        self.assertEqual(ts.full_answers(ts.kept_json("plan.json"))["wifi"], {"name": "Guest", "password": ""})
        for args in (["--wifi-open"], ["--wifi-password-file", self.keys],
                     ["--wifi", "Guest", "--wifi-open", "--wifi-password-file", self.keys]):
            with self.assertRaises(ts.Stop):
                self.plan(*args)

    def test_secret_import_uses_the_same_private_file_checks_as_the_plan(self):
        path = os.path.join(self.d, "pw")
        with open(path, "w") as f:
            f.write("  spaces stay  \n")
        os.chmod(path, 0o644)
        with self.assertRaisesRegex(ts.Stop, "private file"):
            self.run_("secret", "wifi-password", "--from-file", path)
        os.chmod(path, 0o600)
        text = self.run_("secret", "wifi-password", "--from-file", path) + self.plan("--wifi", "Test net")
        self.assertNotIn("spaces stay", text)
        self.assertEqual(ts.full_answers(ts.kept_json("plan.json"))["wifi"]["password"], "  spaces stay  ")

    def test_one_plan_names_everything(self):
        with open(os.path.join(self.d, "ts"), "w") as f:
            f.write("tskey-" + "auth-kABC1CNTRL-abcDEF123")
        with open(os.path.join(self.d, "pw"), "w") as f:
            f.write("correct horse")
        for name in ("ts", "pw"):
            os.chmod(os.path.join(self.d, name), 0o600)
        text = self.plan("--wifi", "Home net", "--wifi-password-file", os.path.join(self.d, "pw"), "--authkey-file", os.path.join(self.d, "ts"),
                         "--drive", "Samsung SSD 870:1234", "--passwordless-sudo")
        for want in ("Acme Flash, 32 GB, serial number AB12", 'exfat "PHOTOS"', "Samsung SSD 870", "1234", "ada@laptop", "Home net", "one-time Tailscale key",
                     "Europe/Berlin", "oakbox", 'Say "go"'):
            self.assertIn(want, text)
        work = os.path.join(self.d, "work", "plan.json")
        with open(work) as f:
            kept = f.read()
        for secret in ("tskey-auth", "correct horse"):
            self.assertNotIn(secret, text + kept)
        self.assertEqual(os.stat(work).st_mode & 0o77, 0)

    def test_refuses_shared_and_redirected_secrets_even_after_planning(self):
        path = os.path.join(self.d, "ts")
        with open(path, "w") as f:
            f.write("tskey-" + "auth-kABC1CNTRL-abcDEF123")
        os.chmod(path, 0o600)
        self.plan("--authkey-file", path)
        os.chmod(path, 0o640)
        with self.assertRaisesRegex(ts.Stop, "private file"):
            ts.full_answers(ts.kept_json("plan.json"))
        os.chmod(path, 0o600)
        os.symlink(path, path + ".link")
        os.mkfifo(path + ".fifo")
        for bad in (path + ".link", path + ".fifo"):
            with self.assertRaisesRegex(ts.Stop, "private file"):
                self.plan("--authkey-file", bad)

    def test_what_is_missing_stops_the_plan(self):
        for more in (["--wifi", "Home net"], ["--join", "birchbox"], ["--drive", "12"], ["--zone", "Mars/Base"]):
            with self.assertRaises(ts.Stop):
                self.plan(*more)
        with self.assertRaises(ts.Stop):
            self.plan(drives=[stick(removable=False)])
        self.assertFalse(os.path.exists(os.path.join(self.d, "work", "plan.json")))

    def test_a_go_belongs_to_one_plan(self):
        self.plan()
        first = ts.kept_json("plan.json")["go"]
        with self.assertRaises(ts.Stop):
            self.run_("make", "--go", "go")
        self.plan("--passwordless-sudo")
        with self.assertRaises(ts.Stop):
            self.run_("make", "--go", first)
        plan = ts.kept_json("plan.json")
        plan["stick"]["serial"] = "OTHER"        # not even by hand
        ts.keep("plan.json", plan)
        with self.assertRaises(ts.Stop):
            self.run_("make", "--go", plan["go"], drives=[stick(serial="OTHER")])


class Writing(Case):
    def make(self, drives=None, target=None, size=12 << 20):
        target = target or os.path.join(self.d, "drive")
        with open(target, "wb") as f:
            f.write(b"old" * (size // 3) + b"\0" * (size % 3))
        opened = []

        def open_drive(want):
            opened.append(want["dev"])
            return os.open(target, os.O_RDWR)
        with mock.patch.object(ts, "open_drive", open_drive):
            try:
                self.run_("make", "--go", ts.kept_json("plan.json")["go"], drives=drives)
            finally:
                self.opened = opened
        with open(target, "rb") as f:
            return f.read()

    def test_the_image_with_the_answers_and_nothing_else(self):
        self.plan("--drive", "1234")
        got = self.make()
        image = small_image()
        place, size = ts.answers_place(lambda o, n: got[o:o + n])
        self.assertEqual((place, size), (70 * 2048, ts.ANSWERS_SIZE))
        self.assertEqual(got[:place] + got[place + size:len(image)], image[:place] + image[place + size:])
        a = json.loads(got[place:place + size])
        self.assertEqual((a["host"], a["owner"], a["keys"], a["drive"]["serial_end"]), ("oakbox", "ada", [key()], "1234"))
        self.assertEqual(got[len(image):], (b"old" * (12 << 20))[len(image):12 << 20])     # not a byte after the image
        self.assertEqual(ts.kept_json("status.json")["step"], "done")
        self.assertEqual(ts.kept("plan.json"), "")          # one go, one stick

    def test_answers_across_two_chunks(self):
        with open(self.image, "wb") as f:
            f.write(small_image(slot=ts.CHUNK // 2048 - 3))
        self.plan()
        got = self.make()
        self.assertEqual(json.loads(got[ts.CHUNK - 3 * 2048:][:ts.ANSWERS_SIZE])["host"], "oakbox")

    def test_another_drive_is_never_opened(self):
        self.plan()
        for now in ([], [stick(serial="OTHER")], [stick(), stick(dev="/dev/sdy")], [stick(dev="/dev/sdy")], [stick(system=True)],
                    [stick(contents=["new partition"])]):
            with self.assertRaises(ts.Stop):
                self.make(drives=now)
            self.assertEqual(self.opened, [], now)

    def test_a_stick_that_lies_is_noticed_and_never_starts(self):
        self.plan()
        real = ts.full_write
        drive = os.path.join(self.d, "drive")

        def fake(fd, off, data):                 # everything past 6 MB lands on the same place, as on a stick sold as bigger
            real(fd, off if off < 6 << 20 else 6 << 20, data)
        with mock.patch.object(ts, "full_write", fake), self.assertRaises(ts.Stop):
            self.make(target=drive)
        with open(drive, "rb") as f:
            self.assertEqual(f.read(ts.HEAD).strip(b"\0"), b"")
        self.assertEqual(ts.kept_json("status.json")["step"], "failed")

    def test_secrets_are_gone_afterwards_and_never_in_a_file(self):
        auth = "tskey-" + "auth-kABC1CNTRL-abcDEF123"
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(sys, "stdin", io.StringIO(auth + "\n")):
            ts.main(["secret", "tailscale-key", "--from-stdin"])
        self.plan()
        got = self.make()
        self.assertIn(auth.encode(), got)
        for d, _dirs, files in os.walk(os.path.join(self.d, "work")):
            for name in files:
                with open(os.path.join(d, name), "rb") as f:
                    self.assertNotIn(b"tskey-auth", f.read(), name)

    def test_a_file_instead_of_a_drive(self):
        out = os.path.join(self.d, "o.iso")
        self.run_("file", "--image", self.image, "--out", out, "--host", "oakbox", "--owner", "ada", "--keys", self.keys, "--zone", "UTC")
        with open(out, "rb") as f:
            self.assertEqual(json.loads(f.read()[70 * 2048:][:ts.ANSWERS_SIZE])["host"], "oakbox")
        self.assertEqual(os.stat(out).st_mode & 0o77, 0)


class Release(Case):
    def manifest(self, data, cut):
        parts = [data[:cut], data[cut:]] if cut else [data]
        return {"answers": 1, "commit": "a" * 40, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(), "zones": ["UTC"], "parts": [
            {"name": f"p{i}", "size": len(p), "sha256": hashlib.sha256(p).hexdigest()} for i, p in enumerate(parts)]}, parts

    def test_the_newest_stable_release_that_has_an_image(self):
        def r(tag, **kw):
            assets = [{"name": n, "browser_download_url": f"https://x/{tag}/{n}"} for n in kw.pop("assets", [ts.MANIFEST])]
            return {"tag_name": tag, "assets": assets, **kw}
        rs = [r("nixos-v3.10.1", assets=[]), r("nixos-v3.2.0-nightly.20270101.1", prerelease=True), r("nixos-v3.9.0"), r("nixos-v3.10.0"),
              r("nixos-v4.0.0", draft=True), r("v9.0.0")]
        self.assertEqual(ts.newest_with_image(rs)[0], "nixos-v3.10.0")
        self.assertEqual(ts.newest_with_image(rs, "nixos-v3.2.0-nightly.20270101.1")[0], "nixos-v3.2.0-nightly.20270101.1")
        with self.assertRaises(ts.Stop):
            ts.newest_with_image(rs, "nixos-v3.10.1")

    def test_parts_become_one_checked_file(self):
        data = small_image()
        m, parts = self.manifest(data, 5 << 20)
        ts.check_manifest(m)
        with self.assertRaises(ts.Stop):
            ts.check_manifest({**m, "size": 1})
        for name, body in zip(("p0", "p1"), parts):
            with open(os.path.join(self.d, name), "wb") as f:
                f.write(body)
        image = {**m, "parts": [{**p, "url": f"file://{self.d}/{p['name']}"} for p in m["parts"]]}
        with mock.patch.object(ts.shutil, "disk_usage", return_value=mock.Mock(free=10**8)), self.assertRaises(ts.Stop):
            ts.fetch(image, lambda *a, **k: None)           # no room: said before the download
        with mock.patch.object(ts.time, "sleep"), mock.patch.object(ts.shutil, "disk_usage", return_value=mock.Mock(free=10**12)):
            whole = ts.fetch(image, lambda *a, **k: None)
            with open(whole, "rb") as f:
                self.assertEqual(f.read(), data)
            os.unlink(whole)
            with open(os.path.join(self.d, "p1"), "r+b") as f:      # damaged on the way
                f.write(b"!")
            with self.assertRaises(ts.Stop):
                ts.fetch(image, lambda *a, **k: None)


if __name__ == "__main__":
    unittest.main()
