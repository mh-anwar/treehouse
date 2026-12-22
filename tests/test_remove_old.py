"""treehouse-remove-old (docs/nixos.md 7.2): what it may touch, what it refuses, and that a power cut after any step
leaves people's folders alone and can be continued or undone. No root: a small old system in a temporary folder."""
import contextlib
from importlib.machinery import SourceFileLoader
import importlib.util
import io
import os
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "nix" / "tools" / "treehouse-remove-old"
loader = SourceFileLoader("treehouse_remove_old", str(TOOL))
ro = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(ro)

LIVE = {"home": "/home", "srv": "/srv", "etc/sharedbox": "/etc/sharedbox", "var/lib/sharedbox": "/var/lib/sharedbox",
        "opt/sharedbox": "/opt/sharedbox", "var/lib/docker": "/var/lib/docker", "nixos": "/"}
FILES = {
    "home/ada/work/a.txt": "ada's", "home/ada/.ssh/id": "key", "srv/shared/repo.git/HEAD": "ref", "nixos/etc/passwd": "new",
    "nixos/nix/store/x-sys/init": "boot", "etc/sharedbox/sharedbox.conf": "A=1", "var/lib/sharedbox/state.json": "{}",
    "opt/sharedbox/agents/t3": "t3", "var/lib/docker/volumes/db/_data/rows": "rows",
    "usr/bin/ls": "old", "usr/lib/os-release": "Old Linux", "usr/local/bin/mine": "a script somebody wrote",
    "etc/passwd": "old", "etc/myapp/conf": "settings", "root/notes.txt": "notes", "root/.npm/_cache/x": "cache",
    "var/cache/apt/x.deb": "deb", "var/lib/dpkg/status": "pkgs", "var/lib/containerd/images/layer": "image",
    "var/lib/postgresql/18/main/PG_VERSION": "18", "var/log/syslog": "log", "var/spool/cron/crontabs/bob": "* * * * *",
    "opt/google/chrome/chrome": "browser", "opt/theirs/tool": "tool", "swap.img": "0" * 9000, "boot/vmlinuz-7": "kernel",
    "nix/store/y-old/bin/x": "old store", "mystery.dat": "?", ".docker/config.json": "{}",
}
ESP = {"EFI/ubuntu/shimx64.efi": "shim", "EFI/ubuntu/grub.cfg": "cfg", "EFI/BOOT/fbx64.efi": "fb",
       "EFI/BOOT/BOOTX64.EFI": "systemd-boot", "EFI/systemd/systemd-bootx64.efi": "systemd-boot",
       "treehouse/fallback-before-nixos/BOOTX64.EFI": "shim", "loader/entries/nixos-a.conf": "x"}


class Cut(Exception):
    """The power goes."""


def snapshot(top):
    """Every path with its type, permissions, inode and content or target."""
    out = {}
    for d, dirs, files in os.walk(top):
        for n in dirs + files:
            p = os.path.join(d, n)
            s = os.lstat(p)
            what = os.readlink(p) if os.path.islink(p) else Path(p).read_bytes() if os.path.isfile(p) else None
            out[os.path.relpath(p, top)] = (s.st_mode, s.st_ino, what)
    return out


class Machine(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.top, self.esp = self.tmp / "old-os", self.tmp / "esp"
        self.build()
        self.fw = {"order": ["0000", "0001", "0002"], "old": [{"num": "0001", "label": "Ubuntu", "loader": "\\EFI\\ubuntu\\shimx64.efi"}],
                   "new": ["0000", "0002"], "disk": "/dev/x", "part": "1"}
        old = {"path": str(self.top), "nixos": "nixos", "majmin": "9:9"}
        self.used = []        # more folders in use: (folder, mount point)
        self.now = "boot-1"
        self.calls = []
        sync = patch.object(os, "fsync", lambda fd: None)   # hundreds of runs, and nothing here really loses power
        sync.start()
        self.addCleanup(sync.stop)
        for name, value in {
            "STATE": str(self.tmp / "state" / "remove-old.json"), "CONFIG": str(self.tmp / "treehouse.nix"),
            "setup": lambda: old, "esp_mount": lambda: str(self.esp), "boot_checks": lambda esp: [],
            "all_mounts": lambda: [("9:9", "/" + k, v) for k, v in [*LIVE.items(), *self.used]] + [("9:9", "/", str(self.top))],
            "configured": lambda base: [], "open_files": lambda base: [], "firmware": lambda esp: self.fw, "sh": self.sh,
            "boot_id": lambda: self.now, "live_folders": lambda o: {}, "fsync_dir": lambda p: None,
        }.items():
            p = patch.object(ro, name, value)
            p.start()
            self.addCleanup(p.stop)

    def build(self):
        for base, files in ((self.top, FILES), (self.esp, ESP)):
            shutil.rmtree(base, ignore_errors=True)
            for f, text in files.items():
                p = base / f
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(text)
        (self.top / "bin").symlink_to("usr/bin")
        (self.top / "var/run").symlink_to("/run")
        (self.top / "mnt").mkdir()
        (self.top / "media").mkdir()
        (self.top / "media/photo.jpg").write_text("a photo")
        # a link to somebody's folder inside a folder that is removed: the link goes, never what it points to
        (self.top / "usr/to-home").symlink_to(self.top / "home")
        shutil.rmtree(self.tmp / "state", ignore_errors=True)

    def sh(self, cmd, check=False):
        self.calls.append(cmd)
        if "--delete-bootnum" in cmd:
            self.fw = {**self.fw, "old": [], "order": [x for x in self.fw["order"] if x != cmd[-1]]}
        if "--create-only" in cmd:
            self.fw = {**self.fw, "old": [{"num": "0007", "label": "Ubuntu", "loader": cmd[-1]}]}
        if "--bootorder" in cmd:
            self.fw = {**self.fw, "order": cmd[-1].split(",")}
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def run_tool(self, what, cut=None, **a):
        steps = [0]

        def step():
            steps[0] += 1
            if steps[0] == cut:
                raise Cut
        args = SimpleNamespace(keep=a.get("keep"), yes=a.get("yes", False))
        with patch.object(ro, "step", step), contextlib.redirect_stdout(io.StringIO()) as out:
            try:
                getattr(ro, f"cmd_{what}")(args)
            finally:
                self.out = out.getvalue()
        return steps[0]

    def plan(self, **a):
        old = ro.setup()
        return ro.make_plan(old, ro.Live(old), **a)

    def live_files(self):
        return {f: (self.top / f).read_text() for f in FILES if any(ro.inside(f, k) for k in LIVE)}

    def assert_live(self):
        want = {f: t for f, t in FILES.items() if any(ro.inside(f, k) for k in LIVE)}
        self.assertEqual(self.live_files(), want)


class Plan(Machine):
    def kinds(self, plan):
        return {i["rel"]: i["kind"] for i in plan["items"]}

    def test_only_listed_things_are_removed_and_possible_data_is_kept(self):
        plan = self.plan()
        k = self.kinds(plan)
        self.assertEqual(plan["refused"], [])
        self.assertEqual({r for r, v in k.items() if v == "remove"},
                         {"bin", "usr", "nix", "swap.img", "boot", "mnt", "root/.npm", "var/cache", "var/run", "var/lib/dpkg", "opt/google"})
        self.assertEqual({r for r, v in k.items() if v == "keep"},
                         {"usr/local", "etc/passwd", "etc/myapp", "root/notes.txt", "var/lib/containerd", "var/lib/postgresql", "var/log",
                          "var/spool", "opt/theirs", ".docker", "media"})
        # somebody's folders, NixOS and what nobody listed stay
        self.assertEqual({r for r, _ in plan["stays"]}, set(LIVE) | {"mystery.dat"})
        # out of /usr before /usr goes
        rels = [i["rel"] for i in plan["items"]]
        self.assertLess(rels.index("usr/local"), rels.index("usr"))

    def test_docker_that_isnt_shared_is_kept(self):
        with patch.dict(LIVE):
            del LIVE["var/lib/docker"]
            self.assertEqual(self.kinds(self.plan())["var/lib/docker"], "keep")

    def test_somebodys_nix_profile_keeps_the_old_store(self):
        (self.top / "nix/var/nix/profiles/per-user/bob").mkdir(parents=True)
        (self.top / "nix/var/nix/profiles/per-user/bob/profile").symlink_to("x")
        self.assertEqual(self.kinds(self.plan())["nix"], "keep")

    def test_refuses_what_is_in_use(self):
        for rel, why in (("usr", "mounted"), ("usr/lib", "contains"), ("swap.img", "mounted")):
            self.used = [(rel, "/somewhere")]
            refused = dict(self.plan()["refused"])
            top = rel.split("/")[0]
            self.assertIn(why, refused[top], rel)
            with self.assertRaises(SystemExit):
                self.run_tool("hold")
            self.assertTrue((self.top / "usr/bin/ls").exists())

    def test_refuses_a_folder_that_shares_an_inode_with_a_live_one(self):
        """The case that would destroy everybody's homes: a listed folder is a live one under another name."""
        old = ro.setup()
        live = ro.Live(old)
        s = os.stat(self.top / "usr/lib")
        live.inodes[(s.st_dev, s.st_ino)] = ("home", "mounted on /home")
        self.assertIn("same folder", dict(ro.make_plan(old, live)["refused"])["usr"])

    def test_refuses_another_filesystem_inside(self):
        old = ro.setup()
        live = ro.Live(old)
        live.dev += 1
        self.assertEqual(ro.make_plan(old, live)["items"], [])

    def test_keep_takes_only_unlisted_names(self):
        self.assertEqual(self.kinds(self.plan(keep=["/mystery.dat"]))["mystery.dat"], "keep")
        for bad in ("home", "usr", "etc", "home/ada", "nixos", "..", "nothing"):
            with self.assertRaises(SystemExit):
                self.plan(keep=[bad])


class Steps(Machine):
    def setUp(self):
        super().setUp()
        patch.object(ro, "health", lambda st, esp: [("restarted", self.now != st["boot_id"], "")]).start()
        self.addCleanup(patch.stopall)

    def assert_held(self):
        held, kept = self.top / ro.HELD, self.top / ro.KEPT
        for f in FILES:
            rel = Path(f)
            if any(ro.inside(f, k) for k in LIVE) or f == "mystery.dat":
                continue
            self.assertFalse((self.top / rel).exists(), f)
            where = held if (held / rel).exists() else kept
            self.assertEqual((where / rel).read_text(), FILES[f])
        self.assertTrue((kept / "var/lib/containerd/images/layer").exists())
        self.assertEqual((self.esp / "EFI/BOOT/BOOTX64.EFI").read_text(), "systemd-boot")
        self.assertFalse((self.esp / "EFI/ubuntu").exists())
        self.assertEqual(self.fw["old"], [])
        self.assert_live()

    def test_hold_then_undo_is_exactly_the_same_machine(self):
        before, esp = snapshot(self.top), {k: v[2] for k, v in snapshot(self.esp).items()}
        fw = self.fw["order"]
        self.run_tool("hold")
        self.assert_held()
        self.run_tool("undo")
        self.assertEqual(snapshot(self.top), before)
        self.assertEqual({k: v[2] for k, v in snapshot(self.esp).items()}, esp)
        self.assertEqual(self.fw["order"], [{"0001": "0007"}.get(x, x) for x in fw])
        self.assertFalse(os.path.exists(ro.STATE))

    def test_a_power_cut_after_any_step_of_hold(self):
        total = self.run_tool("hold")
        self.assertGreater(total, 25)
        for after in ("hold", "undo"):
            for n in range(1, total + 1):
                with self.subTest(step=n, then=after):
                    self.build()
                    self.fw = {"order": ["0000", "0001"], "new": ["0000"], "disk": "/dev/x", "part": "1",
                               "old": [{"num": "0001", "label": "Ubuntu", "loader": "\\EFI\\ubuntu\\shimx64.efi"}]}
                    before = snapshot(self.top)
                    with self.assertRaises(Cut):
                        self.run_tool("hold", cut=n)
                    self.assert_live()
                    self.assertEqual((self.esp / "EFI/BOOT/BOOTX64.EFI").read_text(), "systemd-boot")
                    if after == "hold" and ro.load_state()["state"] != "held":
                        self.run_tool("hold")
                    if after == "hold":
                        self.assert_held()
                    else:
                        self.run_tool("undo")
                        self.assertEqual(snapshot(self.top), before)

    def test_a_power_cut_after_any_step_of_undo(self):
        self.run_tool("hold")
        total = self.run_tool("undo")
        for n in range(1, total + 1):
            with self.subTest(step=n):
                self.build()
                before = snapshot(self.top)
                self.run_tool("hold")
                with self.assertRaises(Cut):
                    self.run_tool("undo", cut=n)
                self.assert_live()
                self.run_tool("undo")
                self.assertEqual(snapshot(self.top), before)

    def test_delete_waits_for_a_restart_and_a_yes_then_keeps_what_may_be_data(self):
        self.run_tool("hold")
        with self.assertRaises(SystemExit):
            self.run_tool("delete", yes=True)
        self.now = "boot-2"
        with self.assertRaises(SystemExit):
            self.run_tool("delete")
        self.assert_held()
        total = self.run_tool("delete", yes=True)
        self.assertFalse((self.top / ro.HELD).exists())
        self.assert_live()
        for f in ("usr/local/bin/mine", "etc/myapp/conf", "root/notes.txt", "var/lib/containerd/images/layer",
                  "var/lib/postgresql/18/main/PG_VERSION", "var/spool/cron/crontabs/bob", "media/photo.jpg"):
            q = f if f in FILES else None
            self.assertEqual((self.top / ro.KEPT / f).read_text(), FILES[q] if q else "a photo")
        self.assertIn("/var/lib/containerd", (self.top / ro.KEPT / "README.txt").read_text())
        for what in ("undo", "hold", "delete"):
            with self.assertRaises(SystemExit):
                self.run_tool(what, yes=True)
        for n in range(1, total + 1):
            with self.subTest(step=n):
                self.build()
                self.now = "boot-1"
                self.run_tool("hold")
                self.now = "boot-2"
                with self.assertRaises(Cut):
                    self.run_tool("delete", cut=n, yes=True)
                self.assert_live()
                if ro.load_state()["state"] != "deleted":
                    self.run_tool("delete", yes=True)
                self.assertFalse((self.top / ro.HELD).exists())
                self.assert_live()
                self.assertTrue((self.top / ro.KEPT / "usr/local/bin/mine").exists())

    def test_delete_stops_at_something_that_came_into_use(self):
        self.run_tool("hold")
        self.now = "boot-2"
        self.used = [(f"{ro.HELD}/usr/lib", "/somewhere")]
        with self.assertRaises(SystemExit):
            self.run_tool("delete", yes=True)
        self.assertTrue((self.top / ro.HELD / "usr/bin/ls").exists())

    def test_delete_stops_when_the_folder_was_swapped(self):
        self.run_tool("hold")
        self.now = "boot-2"
        os.rename(self.top / ro.HELD / "usr", self.tmp / "aside")
        os.rename(self.top / "home", self.top / ro.HELD / "usr")
        with self.assertRaises(SystemExit):
            self.run_tool("delete", yes=True)
        self.assertEqual((self.top / ro.HELD / "usr/ada/work/a.txt").read_text(), "ada's")


class LegacyBios(Steps):
    """The same steps where the old system's kernels are on a /boot partition of its own and there is no firmware entry."""
    BOOT = {"config-7": "c", "initrd.img-7": "i7", "System.map-7": "m", "vmlinuz-7": "k7", "treehouse/initrd-generic-7.img": "r",
            "grub/grub.cfg.old-system": "old menu", "grub/grub.cfg.before-treehouse-nixos": "older menu"}
    STAYS = {"grub/grub.cfg": "new menu", "grub/grubenv": "env", "grub/i386-pc/normal.mod": "mod", "grub/unicode.pf2": "font",
             "nixos/grub/entries.cfg": "entries", "nixos/kernels/x-bzImage": "kernel", "nixos/loader/core.img": "core", "theirs.txt": "?"}

    def setUp(self):
        super().setUp()
        self.fw = {"order": [], "old": [], "new": []}
        patch.object(ro, "esp_mount", lambda: None).start()
        patch.object(ro, "BOOT", str(self.esp)).start()

    def build(self):
        super().build()
        shutil.rmtree(self.esp)
        for f, text in {**self.BOOT, **self.STAYS}.items():
            (self.esp / f).parent.mkdir(parents=True, exist_ok=True)
            (self.esp / f).write_text(text)
        (self.esp / "initrd.img-7").chmod(0o600)
        (self.esp / "treehouse").chmod(0o700)
        for name in ("vmlinuz", "vmlinuz.old", "initrd.img"):
            (self.esp / name).symlink_to(name.split(".old")[0] + "-7")

    def without_inodes(self):
        return {k: (v[0], v[2]) for k, v in snapshot(self.esp).items()}

    def assert_held(self):
        left = {k for k, v in snapshot(self.esp).items() if v[2] is not None}
        self.assertEqual(left, set(self.STAYS))
        held = self.top / ro.HELD / ro.BOOT_HELD
        for f, text in self.BOOT.items():
            self.assertEqual((held / f).read_text(), text)
        self.assertEqual(os.readlink(held / "vmlinuz"), "vmlinuz-7")
        self.assert_live()

    def test_hold_then_undo_is_exactly_the_same_machine(self):
        before, boot = snapshot(self.top), self.without_inodes()
        self.run_tool("hold")
        self.assert_held()
        self.run_tool("undo")
        self.assertEqual(snapshot(self.top), before)
        self.assertEqual(self.without_inodes(), boot)

    def test_a_power_cut_after_any_step_of_hold(self):
        total = self.run_tool("hold")
        for after in ("hold", "undo"):
            for n in range(1, total + 1):
                with self.subTest(step=n, then=after):
                    self.build()
                    boot = self.without_inodes()
                    with self.assertRaises(Cut):
                        self.run_tool("hold", cut=n)
                    if after == "undo":
                        self.run_tool("undo")
                        self.assertEqual(self.without_inodes(), boot)
                    elif ro.load_state()["state"] != "held":
                        self.run_tool("hold")
                        self.assert_held()

    def test_a_power_cut_after_any_step_of_undo(self):
        self.run_tool("hold")
        total = self.run_tool("undo")
        for n in range(1, total + 1):
            with self.subTest(step=n):
                self.build()
                boot = self.without_inodes()
                self.run_tool("hold")
                with self.assertRaises(Cut):
                    self.run_tool("undo", cut=n)
                if os.path.exists(ro.STATE):
                    self.run_tool("undo")
                self.assertEqual(self.without_inodes(), boot)


class Parts(unittest.TestCase):
    def test_a_legacy_bios_machine_gets_its_own_menu(self):
        text = 'converted = {\n  boot = "bios";  # legacy BIOS\n  bootDevice = "/dev/x";\n};\n'
        new = ro.with_own_menu(text)
        self.assertEqual(new, text.replace("legacy BIOS\n", "legacy BIOS\n  ownBootMenu = true;\n"))
        self.assertEqual(ro.with_own_menu(new), new)
        with self.assertRaises(SystemExit):
            ro.with_own_menu("converted = { };\n")

    def test_what_a_legacy_bios_machine_needs_to_start_without_the_old_system(self):
        with tempfile.TemporaryDirectory() as d, patch.object(ro, "BOOT", d):
            files = {"nixos/kernels/a": "", "nixos/kernels/b": "", "nixos/rescue/bzImage": "", "grub/grub.cfg": "# this is written by NixOS\n",
                     "grub/grubenv": "# GRUB Environment Block\n".ljust(1024, "#"),
                     "nixos/grub/entries.cfg": "# promoted: yes\n" + "".join(
                         f"menuentry 'x' --id {i} {{\n\tif linux /nixos/{k} init=/x; then true; else reboot; fi\n}}\n"
                         for i, k in (("treehouse-nixos", "kernels/a"), ("treehouse-nixos-gen-4", "kernels/b"), ("treehouse-nixos-rescue", "rescue/bzImage")))}
            for f, t in files.items():
                (Path(d) / f).parent.mkdir(parents=True, exist_ok=True)
                (Path(d) / f).write_text(t)
            self.assertEqual([c for c in ro.boot_checks(None) if not c[1]], [])
            (Path(d) / "nixos/kernels/b").unlink()
            self.assertEqual([c[2] for c in ro.boot_checks(None) if not c[1]], ["/nixos/kernels/b"])

    def test_configuration_without_the_old_system(self):
        text = ('  converted = {\n    promoted = true;\n    binds = [ "/home" ];\n    previousLoader = "/EFI/ubuntu/shimx64.efi";\n'
                '    previousLinux = {\n      kernel = "/vmlinuz";\n      args = "ro {x}";\n    };\n  };\n')
        self.assertEqual(ro.without_previous(text), '  converted = {\n    promoted = true;\n    binds = [ "/home" ];\n  };\n')

    def test_mounts_of_a_converted_machine(self):
        text = ("30 1 259:2 /nixos / rw - ext4 /dev/x rw\n31 30 259:2 / /old-os rw - ext4 /dev/x rw\n"
                "32 30 259:2 /home /home rw - ext4 /dev/x rw\n33 30 8:1 / /data rw - ext4 /dev/y rw\n"
                "34 30 259:2 /srv/a\\040b /mnt rw - ext4 /dev/x rw\n")
        with patch.object(ro, "read", lambda p, d="": text):
            self.assertEqual(ro.find_old_root(), {"path": "/old-os", "nixos": "nixos", "majmin": "259:2"})
        self.assertIn(("259:2", "/srv/a b", "/mnt"), ro.mounts(text))
        with patch.object(ro, "read", lambda p, d="": "30 1 259:2 / / rw - ext4 /dev/x rw\n"):
            self.assertIsNone(ro.find_old_root())

    def test_a_folder_bound_from_the_same_filesystem_is_a_mount_point(self):
        text = "30 1 259:2 /nixos / rw - ext4 /dev/x rw\n32 30 259:2 /home /home rw - ext4 /dev/x rw\n"
        real = os.stat
        state = {"boot_id": "x", "items": [], "live": {"/home": {"root": "/home", "ino": 5}}}
        with patch.object(ro, "read", lambda p, d="": text if p.endswith("mountinfo") else d), \
                patch.object(ro, "sh", lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr="")), \
                patch.object(ro, "boot_checks", lambda esp: []), \
                patch.object(ro.os, "stat", lambda p, **k: SimpleNamespace(st_ino=5) if p == "/home" else real(p, **k)):
            self.assertIn(("/home is the same folder as before", True, ""), ro.health(state, None))

    def test_firmware_entries(self):
        g = "1c2122ab-a282-4979-b26f-e668110166e1"
        text = (f"BootCurrent: 0007\nBootOrder: 0003,0000,0007\n"
                f"Boot0000* Ubuntu\tHD(1,GPT,{g},0x800,0x219800)/\\EFI\\ubuntu\\shimx64.efi0400\n"
                f"Boot0002* Ubuntu on another drive\tHD(1,GPT,ffffffff-a282-4979-b26f-e668110166e1,0x800,0x1)/\\EFI\\ubuntu\\shimx64.efi\n"
                f"Boot0003* treehouse NixOS\tHD(1,GPT,{g},0x800,0x219800)/\\EFI\\systemd\\systemd-bootx64.efi\n"
                f"Boot0007* A drive\tPciRoot(0x0)/Sata(1,65535,0)/HD(1,GPT,{g},0x800,0x219800)0000424f\n")
        fw = ro.parse_firmware(text, g)
        self.assertEqual(fw["old"], [{"num": "0000", "label": "Ubuntu", "loader": "\\EFI\\ubuntu\\shimx64.efi"}])
        self.assertEqual(fw["new"], ["0003", "0007"])


if __name__ == "__main__":
    unittest.main()
