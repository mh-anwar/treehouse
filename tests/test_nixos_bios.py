"""Legacy-BIOS machines moved onto NixOS in place (docs/nixos.md 7.1): NixOS's GRUB entries file and its files on
/boot (nix/tools/treehouse-grub-entries), and treehouse-convert's BIOS helpers. No root, no GRUB needed (entries
are parsed with grub-script-check when it is installed)."""
from importlib.machinery import SourceFileLoader
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parents[1] / "nix" / "tools"


def load(name):
    loader = SourceFileLoader(name.replace("-", "_"), str(TOOLS / name))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


ge = load("treehouse-grub-entries")
conv = load("treehouse-convert")
gd = load("treehouse-grub-disk")
gd_booted_by = gd.booted_by
GRUB_SCRIPT_CHECK = shutil.which("grub-script-check")


class Store:
    """A fake Nix store and system profile: systems with kernel, initrd, init, kernel-params, and optionally an
    initrd-secrets appender."""

    def __init__(self, root):
        self.root = Path(root)
        self.prof = self.root / "profiles" / "system"
        self.prof.parent.mkdir(parents=True)
        (self.root / "profiles" / "system-profiles").mkdir()

    def system(self, name, kernel="k1", initrd="i1", secrets=False):
        s = self.root / "store" / f"{name}-nixos-system"
        s.mkdir(parents=True)
        for part, target, content in (("kernel", f"{kernel}-linux/bzImage", b"K" * 1000 + kernel.encode()),
                                      ("initrd", f"{initrd}-initrd/initrd", b"I" * 2000 + initrd.encode())):
            t = self.root / "store" / target
            t.parent.mkdir(parents=True, exist_ok=True)
            if not t.exists():
                t.write_bytes(content)
            (s / part).symlink_to(t)
        (s / "init").write_text("#!/bin/sh\n")
        (s / "kernel-params").write_text("panic=10 root=fstab")
        (s / "nixos-version").write_text("26.11.test")
        if secrets:
            a = s / "append-initrd-secrets"
            a.write_text("#!/bin/sh\nprintf 'SECRETS' >> \"$1\"\n")
            a.chmod(0o755)
        return str(s)

    def generation(self, n, system, current=False):
        link = self.prof.parent / f"system-{n}-link"
        link.symlink_to(system)
        if current:
            if self.prof.is_symlink():
                self.prof.unlink()
            self.prof.symlink_to(link.name)

    def good(self, system):
        g = self.root / "profiles" / "system-profiles" / "last-good"
        if g.is_symlink():
            g.unlink()
        g.symlink_to(system)


class Entries(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.st = Store(self.tmp)
        self.boot = Path(self.tmp) / "boot"
        self.boot.mkdir()
        self.state = Path(self.tmp) / "state"
        self.state.mkdir()
        rescue = Path(self.tmp) / "rescue"
        rescue.mkdir()
        (rescue / "bzImage").write_bytes(b"R" * 300)
        (rescue / "initrd").write_bytes(b"r" * 300)
        self.cfg = {"bootMount": str(self.boot), "allowNotMounted": True, "dir": "nixos", "bootUuid": "UUID-1",
                    "generations": 3, "reserveMB": 0, "promoted": False, "profile": str(self.st.prof),
                    "lastGood": str(Path(self.tmp) / "profiles" / "system-profiles" / "last-good"),
                    "stateDir": str(self.state), "grubScriptCheck": GRUB_SCRIPT_CHECK or "",
                    "rescue": {"kernel": str(rescue / "bzImage"), "initrd": str(rescue / "initrd"), "cmdline": "init=/x"},
                    "previous": {"kernel": "/vmlinuz", "initrd": "/initrd.img", "args": "root=/dev/vg/root ro",
                                 "title": "previous system (before NixOS)"}}
        p = patch.object(ge, "real", side_effect=lambda q: os.path.realpath(q) if os.path.lexists(q) and q != "/run/booted-system" else "")
        p.start()
        self.addCleanup(p.stop)

    def text(self):
        return (self.boot / "nixos" / "grub" / "entries.cfg").read_text()

    def three(self, good=2):
        a, b, c = (self.st.system(x, kernel=f"k{x}", initrd=f"i{x}") for x in "abc")
        self.st.generation(1, a)
        self.st.generation(2, b)
        self.st.generation(3, c, current=True)
        if good:
            self.st.good({1: a, 2: b, 3: c}[good])
        return a, b, c

    def test_not_promoted_chooses_nothing(self):
        self.three()
        ge.install(self.cfg)
        t = self.text()
        self.assertNotIn("set default", t)
        for eid in ("treehouse-nixos", "treehouse-nixos-fallback", "treehouse-nixos-rescue", "treehouse-nixos-previous"):
            self.assertIn(f"--id {eid} {{", t)
        self.assertIn("treehouse.grub=fallback", t)
        self.assertIn("\tif linux /vmlinuz root=/dev/vg/root ro treehouse.grub=previous treehouse.try=${th_try} "
                      "treehouse.once=${boot_once}; then true; else reboot; fi", t)
        self.assertIn("\tif initrd /initrd.img; then true; else reboot; fi", t)
        self.assertIn("search --no-floppy --fs-uuid --set=root UUID-1", t)
        self.assertNotIn("fallback=", t)   # GRUB's fallback takes numbers only: never relied on
        # every load is guarded: a kernel GRUB can't load reboots instead of stopping at the menu
        loads = [ln.strip() for ln in t.splitlines() if ln.strip().startswith(("linux ", "initrd ", "if linux", "if initrd"))]
        self.assertTrue(loads and all(ln.endswith("then true; else reboot; fi") for ln in loads), loads)

    def test_promoted_counter_picks_current_then_last_good(self):
        a, b, c = self.three()
        self.cfg["promoted"] = True
        ge.install(self.cfg)
        t = self.text()
        self.assertIn('if [ -z "${boot_once}" ]; then', t)
        self.assertIn('if [ -z "${th_try}" ]; then set default="treehouse-nixos-fallback"', t)   # not counted
        self.assertIn('elif [ "${th_try}" = 1 ]; then set default="treehouse-nixos"', t)
        self.assertIn('elif [ "${th_try}" = 2 ]; then set default="treehouse-nixos-fallback"', t)
        self.assertIn('elif [ "${th_try}" = 3 ]; then set default="treehouse-nixos-previous"', t)
        self.assertNotIn("fallback=", t)
        # the choice comes after every entry (a file cut short never names an entry that isn't there)
        self.assertGreater(t.index('if [ -z "${boot_once}" ]'), t.rindex("menuentry "))
        # the current version's entry boots c, the fallback b
        cur = t.split("--id treehouse-nixos {", 1)[1].split("}", 1)[0]
        fb = t.split("--id treehouse-nixos-fallback {", 1)[1].split("}", 1)[0]
        self.assertIn(f"init={c}/init", cur)
        self.assertIn(f"init={b}/init", fb)

    def test_a_version_recorded_bad_is_skipped(self):
        a, b, c = self.three()
        self.cfg["promoted"] = True
        (self.state / "bad-default").write_text(c + "\n")
        ge.install(self.cfg)
        t = self.text()
        self.assertIn('elif [ "${th_try}" = 1 ]; then set default="treehouse-nixos-fallback"', t)
        # a new version installed afterwards is tried again
        d = self.st.system("d", kernel="kd", initrd="id")
        self.st.generation(4, d, current=True)
        ge.install(self.cfg)
        self.assertIn('elif [ "${th_try}" = 1 ]; then set default="treehouse-nixos"', self.text())

    def test_blessed_current_has_no_fallback_entry(self):
        self.three(good=3)
        self.cfg["promoted"] = True
        ge.install(self.cfg)
        t = self.text()
        self.assertNotIn("treehouse-nixos-fallback", t)
        self.assertIn('elif [ "${th_try}" = 2 ]; then set default="treehouse-nixos"', t)

    def test_promoted_by_state_file(self):
        self.three()
        (self.state / "promoted").write_text("1\n")
        ge.install(self.cfg)
        self.assertIn("# promoted: yes", self.text())
        self.assertIn('if [ -z "${boot_once}" ]; then', self.text())
        (self.state / "promoted").unlink()
        ge.install(self.cfg)
        self.assertNotIn("set default", self.text())

    def test_files_copied_shared_and_cleaned_up(self):
        a = self.st.system("a", kernel="kx", initrd="ix")
        b = self.st.system("b", kernel="kx", initrd="ix")   # same kernel and initrd: one copy
        self.st.generation(1, a)
        self.st.generation(2, b, current=True)
        ge.install(self.cfg)
        kdir = self.boot / "nixos" / "kernels"
        self.assertEqual(len(os.listdir(kdir)), 2)
        self.assertEqual(oct((kdir / os.listdir(kdir)[0]).stat().st_mode & 0o777), "0o600")
        self.assertTrue((self.boot / "nixos" / "rescue" / "bzImage").exists())
        c = self.st.system("c", kernel="ky", initrd="iy")
        self.st.generation(3, c, current=True)
        self.cfg["generations"] = 1
        ge.install(self.cfg)
        self.assertEqual(len(os.listdir(kdir)), 2)   # only c's kernel and initrd are left
        self.assertTrue(all("ky" in n or "iy" in n for n in os.listdir(kdir)))

    def test_a_damaged_copy_is_replaced(self):
        a = self.st.system("a")
        self.st.generation(1, a, current=True)
        ge.install(self.cfg)
        kdir = self.boot / "nixos" / "kernels"
        k = next(n for n in os.listdir(kdir) if not n.endswith("-initrd"))
        good = (kdir / k).read_bytes()
        (kdir / k).write_bytes(b"X" * len(good))     # same size, other bytes
        ge.install(self.cfg)
        self.assertEqual((kdir / k).read_bytes(), good)

    def test_initrd_secrets_appended(self):
        a = self.st.system("a", secrets=True)
        self.st.generation(1, a, current=True)
        ge.install(self.cfg)
        kdir = self.boot / "nixos" / "kernels"
        initrds = [n for n in os.listdir(kdir) if n.endswith("-initrd")]
        self.assertEqual(len(initrds), 1)
        self.assertTrue((kdir / initrds[0]).read_bytes().endswith(b"SECRETS"))

    def test_generation_count_keeps_last_good_and_booted(self):
        systems = [self.st.system(f"s{i}", kernel=f"k{i}", initrd=f"i{i}") for i in range(6)]
        for i, s in enumerate(systems):
            self.st.generation(i + 1, s, current=(i == 5))
        self.st.good(systems[0])
        self.cfg["generations"] = 2
        ge.install(self.cfg)
        t = self.text()
        self.assertIn(f"init={systems[5]}/init", t)
        self.assertIn(f"init={systems[4]}/init", t)
        self.assertIn(f"init={systems[0]}/init", t)   # last good, however old
        self.assertNotIn(f"init={systems[2]}/init", t)

    def test_not_enough_room_drops_old_versions_then_refuses(self):
        systems = [self.st.system(f"s{i}", kernel=f"k{i}", initrd=f"i{i}") for i in range(4)]
        for i, s in enumerate(systems):
            self.st.generation(i + 1, s, current=(i == 3))
        self.st.good(systems[2])
        self.cfg["generations"] = 4
        # room for the current one, the last good one and the rescue system only
        with patch.object(ge, "free_bytes", return_value=2 * (1001 + 2001) + 600 + 10):
            ge.install(self.cfg)
        t = self.text()
        self.assertIn(f"init={systems[3]}/init", t)
        self.assertIn(f"init={systems[2]}/init", t)
        self.assertNotIn(f"init={systems[1]}/init", t)
        before = t
        d = self.st.system("d", kernel="kd", initrd="id")
        self.st.generation(5, d, current=True)
        with patch.object(ge, "free_bytes", return_value=100):
            with self.assertRaises(SystemExit):
                ge.install(self.cfg)
        self.assertEqual(self.text(), before)   # the old entries stay

    @unittest.skipUnless(GRUB_SCRIPT_CHECK, "grub-script-check not installed")
    def test_entries_parse(self):
        self.three()
        for promoted in (False, True):
            self.cfg["promoted"] = promoted
            ge.install(self.cfg)
            r = subprocess.run([GRUB_SCRIPT_CHECK, str(self.boot / "nixos" / "grub" / "entries.cfg")])
            self.assertEqual(r.returncode, 0)


    def own_menu(self):
        self.cfg.update(promoted=True, ownMenu=True, previous=None)
        (self.boot / "grub").mkdir(exist_ok=True)
        (self.boot / "grub" / "grub.cfg").write_text("old menu")
        ge.install(self.cfg)

    def test_own_menu_replaces_the_old_systems_and_gives_it_back(self):
        self.three()
        self.own_menu()
        cfg = self.boot / "grub" / "grub.cfg"
        self.assertTrue(cfg.read_text().startswith(ge.MENU_MARK))
        ge.install(self.cfg)
        self.assertEqual((self.boot / "grub" / "grub.cfg.old-system").read_text(), "old menu")
        self.assertIn('elif [ "${th_try}" = 3 ]; then set default="treehouse-nixos-rescue"', self.text())
        self.assertIn('else set default="treehouse-nixos-fallback"', self.text())
        self.assertNotIn("loader-test", self.text())
        self.cfg["ownMenu"] = False
        ge.install(self.cfg)
        self.assertEqual(cfg.read_text(), "old menu")

    def test_two_at_once_take_turns(self):
        """A switch right after a boot met the boot's own rewrite: both used entries.cfg.new, and the switch failed."""
        self.three()
        conf = Path(self.tmp) / "cfg.json"
        conf.write_text(json.dumps(self.cfg))
        with patch.object(sys, "argv", ["x", "--config", str(conf)]):
            second = threading.Thread(target=ge.main)
            with open(self.state / "grub-entries.lock", "w") as f:
                fcntl.flock(f, fcntl.LOCK_EX)
                second.start()
                second.join(0.5)
                self.assertTrue(second.is_alive())
                self.assertFalse((self.boot / "nixos").exists())
            second.join(20)
        self.assertIn("--id treehouse-nixos {", self.text())

    def test_own_menu_waits_for_promotion(self):
        self.three()
        self.cfg.update(ownMenu=True, promoted=False)
        with self.assertRaises(SystemExit):
            ge.install(self.cfg)
        self.assertFalse((self.boot / "nixos").exists())

    @unittest.skipUnless(GRUB_SCRIPT_CHECK, "grub-script-check not installed")
    def test_own_menu_parses(self):
        self.three()
        self.own_menu()
        self.assertEqual(subprocess.run([GRUB_SCRIPT_CHECK, str(self.boot / "grub" / "grub.cfg")]).returncode, 0)


class GrubOnTheDisk(unittest.TestCase):
    """treehouse-grub-disk: the bytes it writes, on a file laid out like a disk whose GRUB is another system's."""
    START, SIZE = 2048, 2048

    def core(self, sectors, fill):
        return bytearray(fill * 500) + struct.pack("<QHH", 2, sectors - 1, 0x820) + fill * (512 * (sectors - 1) - 100)

    def setUp(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        self.disk, self.grub = tmp / "disk", tmp / "grub"
        self.boot_img = bytearray(b"\xeb\x63" + b"NEW GRUB".ljust(508, b"n") + b"\x55\xaa")
        old_first = bytearray(b"\xeb\x63" + b"OLD GRUB".ljust(508, b"o") + b"\x55\xaa")
        struct.pack_into("<Q", old_first, gd.KERNEL_SECTOR, self.START)
        self.old_core = gd.patched_core(bytes(self.core(117, b"O")), self.START)
        d = bytearray(4 * 1024 * 1024)
        d[:512] = old_first
        d[self.START * 512:self.START * 512 + len(self.old_core)] = self.old_core
        d[4096 * 512:] = b"P" * (len(d) - 4096 * 512)
        self.disk.write_bytes(d)
        self.before = bytes(d)
        (self.grub / "lib/grub/i386-pc").mkdir(parents=True)
        (self.grub / "lib/grub/i386-pc/boot.img").write_bytes(self.boot_img)
        (tmp / "boot/nixos/loader").mkdir(parents=True)
        self.new = bytes(self.core(212, b"N"))
        (tmp / "boot/nixos/loader/core.img").write_bytes(self.new)
        info = {"disk": str(self.disk), "start": self.START, "size": self.SIZE, "part": "p", "id": "i"}
        for name, value in {"GRUB": str(self.grub), "config": lambda: {"bootMount": str(tmp / "boot"), "dir": "nixos"},
                            "disk_info": lambda d: info, "saved_sector": lambda i: str(tmp / "saved"),
                            "booted_by": lambda: (self.via, "p")}.items():
            p = patch.object(gd, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.via = gd.core_id(self.new)
        self.arg = SimpleNamespace(disk=str(self.disk))

    def test_write_goes_beside_the_old_one_and_undo_gives_the_first_sector_back(self):
        gd.cmd_write(self.arg)
        d = self.disk.read_bytes()
        at = struct.unpack_from("<Q", d, gd.KERNEL_SECTOR)[0]
        self.assertEqual(at, self.START + self.SIZE // 2)
        self.assertEqual(struct.unpack_from("<QHH", d, at * 512 + gd.BLOCKLIST), (at + 1, len(self.new) // 512, 0x820))
        self.assertEqual(d[(at + 1) * 512:(at + 1) * 512 + len(self.new) - 512], self.new[512:])
        # everything else is as it was: the signature and partition table, the old GRUB, the partitions behind it
        self.assertEqual(d[gd.KEEP_FROM:at * 512], self.before[gd.KEEP_FROM:at * 512])
        self.assertEqual(d[4096 * 512:], self.before[4096 * 512:])
        gd.cmd_write(self.arg)       # there already: nothing happens
        self.assertEqual(self.disk.read_bytes(), d)
        gd.cmd_undo(self.arg)
        self.assertEqual(self.disk.read_bytes()[:at * 512], self.before[:at * 512])

    def test_the_way_back_is_on_the_disk_before_the_disk_changes(self):
        """A power cut right after the switch lost the saved sector: its folder entry was still only in memory."""
        steps, write = [], gd.pwrite
        with patch.object(gd, "fsync_dir", lambda p: steps.append(("saved", (Path(p) / "saved").exists()))), \
                patch.object(gd, "pwrite", lambda fd, at, data: (steps.append(at), write(fd, at, data))):
            gd.cmd_write(self.arg)
        self.assertEqual(steps, [("saved", True), self.START + self.SIZE // 2, 0])

    def test_a_newer_one_goes_into_the_other_half_and_undo_still_finds_the_first(self):
        gd.cmd_write(self.arg)
        self.assertEqual(gd.slots(2048, 2048, 3072, 213, 214), 2048)

    def test_not_written_unless_this_boot_came_through_it(self):
        self.via = ""
        with self.assertRaises(SystemExit):
            gd.cmd_write(self.arg)
        self.assertEqual(self.disk.read_bytes(), self.before)

    def test_refuses_what_it_does_not_know(self):
        for change in (lambda d: d.__setitem__(slice(2, 10), b"SOMELOAD"),                       # not GRUB
                       lambda d: struct.pack_into("<Q", d, gd.KERNEL_SECTOR, 63),               # not in the partition
                       lambda d: d.__setitem__(slice(self.START * 512, self.START * 512 + 512), bytes(512))):   # no core there
            d = bytearray(self.before)
            change(d)
            self.disk.write_bytes(d)
            with self.assertRaises(SystemExit):
                gd.cmd_write(self.arg)
            self.assertEqual(self.disk.read_bytes(), bytes(d))
        with self.assertRaises(SystemExit):
            gd.slots(2048, 2048, 2048, 1100, 214)      # the old one reaches into the other half

    def test_which_grub_started_this_boot(self):
        self.assertEqual(gd_booted_by("init=/x treehouse.loader=ab12 treehouse.disk=C6B8-1"), ("ab12", "c6b8-1"))
        self.assertEqual(gd_booted_by("init=/x treehouse.loader= treehouse.disk="), ("", ""))


class ConvertBios(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def etc(self):
        e = self.tmp / "etc"
        e.mkdir()
        (e / "passwd").write_text(
            "root:x:0:0:root:/root:/bin/bash\n"
            "gandalf:x:1001:1001::/home/gandalf:/bin/bash\n"
            "pippin:x:1002:1002::/home/pippin:/bin/bash\n"
            "davehooda:x:2000:2000::/home/davehooda:/bin/bash\n"
            "nixbld1:x:30001:30000::/var/empty:/sbin/nologin\n"
            "nobody:x:65534:65534::/nonexistent:/usr/sbin/nologin\n")
        (e / "shadow").write_text("gandalf:H1:1::::::\npippin:H2:1::::::\ndavehooda:!:1::::::\nnixbld1:!:1::::::\n")
        (e / "group").write_text(
            "sudo:x:27:gandalf,pippin\n"
            "gandalf:x:1001:\npippin:x:1002:\n"
            "ssh-users:x:1003:gandalf,pippin,davehooda\n"
            "davehooda:x:2000:\n"
            "friends:x:2999:davehooda\n"
            "nixbld:x:30000:nixbld1\n")
        (e / "subuid").write_text("davehooda:100000:65536\ngandalf:165536:65536\npippin:231072:65536\n")
        return e

    def test_every_person_is_carried_and_sudo_becomes_wheel(self):
        users, passwd, shadow, group = conv.carry_accounts(1002, etc=str(self.etc()))
        self.assertEqual(users, ["gandalf", "pippin", "davehooda"])
        self.assertIn("gandalf:x:1001:1001::/home/gandalf:/run/current-system/sw/bin/bash", passwd)
        self.assertEqual(len(shadow), 3)
        self.assertIn("wheel:x:1:gandalf", group)                 # the owner gets wheel from the module
        self.assertIn("ssh-users:x:1003:gandalf,davehooda", group)  # a declared group: once, owner left out
        self.assertEqual(sum(1 for g in group if g.startswith("ssh-users:")), 1)
        self.assertFalse(any(g.startswith(("nixbld", "sudo:")) for g in group))

    def test_owner_subids(self):
        e = self.etc()
        self.assertEqual(conv.owner_subid("pippin", etc=str(e)), 231072)
        self.assertIsNone(conv.owner_subid("nobody", etc=str(e)))

    def test_extra_sudoers(self):
        d = self.tmp / "sudoers.d"
        d.mkdir()
        (d / "README").write_text("# read me\n")
        (d / "90-pippin").write_text("pippin ALL=(ALL) NOPASSWD:ALL\n")
        (d / "hk").write_text("# hackathon\n%friends ALL=(pippin) NOPASSWD: /opt/hk/bin/hk\n")
        (d / "old.bak").write_text("ignored ALL=(ALL) ALL\n")
        (d / "sharedbox-x").write_text("ignored ALL=(ALL) ALL\n")
        self.assertEqual(conv.extra_sudoers("pippin", d=str(d)),
                         [f"# {d}/hk", "%friends ALL=(pippin) NOPASSWD: /opt/hk/bin/hk"])

    def test_grub_d_block_and_strip(self):
        script = conv.grub_d_script("e381-uuid")
        self.assertIn("search --no-floppy --fs-uuid --set=th_nixos_dev e381-uuid", script)
        self.assertIn('source "(${th_nixos_dev})/nixos/grub/entries.cfg"', script)
        out = subprocess.run(["sh"], input=script, capture_output=True, text=True).stdout
        cfg = ("### BEGIN /etc/grub.d/42_x ###\nmenuentry a {\n}\n### END /etc/grub.d/42_x ###\n\n"
               f"### BEGIN {conv.GRUB_D_NIXOS} ###\n{out}### END {conv.GRUB_D_NIXOS} ###\n")
        self.assertNotIn("entries.cfg", conv.strip_block(cfg))
        before = "### BEGIN /etc/grub.d/42_x ###\nmenuentry a {\n}\n### END /etc/grub.d/42_x ###\n\n"
        self.assertEqual([x for x in conv.strip_block(cfg).splitlines() if x.strip()],
                         [x for x in before.splitlines() if x.strip()])
        self.assertIn("menuentry a", conv.strip_block(cfg))
        if GRUB_SCRIPT_CHECK:
            r = subprocess.run([GRUB_SCRIPT_CHECK], input=out, text=True)
            self.assertEqual(r.returncode, 0)

    def test_fallback_guard_parses(self):
        r = subprocess.run(["sh", "-n"], input=conv.FALLBACK_SH, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        py = conv.FALLBACK_SH.split("<<'PYEOF'\n", 1)[1].split("\nPYEOF\n", 1)[0]
        compile(py, "nixos-fallback", "exec")
        self.assertIn(f"ExecStart={conv.FALLBACK_SCRIPT}", conv.FALLBACK_UNIT_TEXT)

    def test_previous_system_args_never_carry_nixos_entry_words(self):
        b = self.tmp / "boot"
        b.mkdir()
        (b / "vmlinuz").write_text("k")
        (b / "initrd.img").write_text("i")
        line = ("BOOT_IMAGE=/vmlinuz root=/dev/mapper/vg-lv ro panic=10 treehouse.grub=previous treehouse.try= "
                "treehouse.once=true\n")
        with patch.object(conv, "grub_cmdline", return_value=line):
            self.assertEqual(conv.previous_linux(str(b))["args"], "root=/dev/mapper/vg-lv ro panic=10")

    def test_bios_configuration(self):
        facts = {"host": "aspenbox", "tz": "UTC", "owner": "pippin", "owner_uid": 1002, "owner_subid": 231072,
                 "keys": ["ssh-ed25519 AAAA x"], "swap_gb": 8, "generations": 4, "boot_mb": 1945, "wifi": False,
                 "mitigations_off": True, "ids": {"sshUsers": 1003}, "data": [], "root_uuid": "ROOT",
                 "root_fstype": "ext4", "boot_mode": "bios", "boot": {"uuid": "BOOT", "fstype": "ext4"},
                 "previous": {"kernel": "/vmlinuz", "initrd": "/initrd.img", "args": "root=/dev/mapper/vg-lv ro"},
                 "binds": ["/home", "/opt/hk"], "sudoers": ["# /etc/sudoers.d/hk", "%friends ALL=(pippin) NOPASSWD: ${X}"]}
        _flake, nix = conv.configs(facts, "github:mh-anwar/treehouse")
        self.assertIn('boot = "bios";', nix)
        self.assertIn('bootDevice = "/dev/disk/by-uuid/BOOT";', nix)
        self.assertIn('args = "root=/dev/mapper/vg-lv ro";', nix)
        self.assertIn("ownerSubIdStart = 231072;", nix)
        self.assertIn('binds = [ "/home" "/opt/hk" ];', nix)
        self.assertIn("NOPASSWD: ''${X}", nix)   # escaped inside the Nix string
        self.assertNotIn("espDevice", nix)
        self.assertIn("# /boot partition: 1945 MB", nix)
        if shutil.which("nix-instantiate"):
            f = self.tmp / "t.nix"
            f.write_text(nix)
            r = subprocess.run(["nix-instantiate", "--parse", str(f)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
