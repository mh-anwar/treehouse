"""treehouse-boot-order (docs/nixos.md 3.1): which version starts after one that fails, and what "last good" may be."""
import contextlib
from importlib.machinery import SourceFileLoader
import importlib.util
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

TOOL = Path(__file__).resolve().parents[1] / "nix" / "tools" / "treehouse-boot-order"
loader = SourceFileLoader("treehouse_boot_order", str(TOOL))
bo = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(bo)


def next_start(names, preferred):
    """What systemd-boot starts (boot.c, config_select_default_entry): `preferred` while it has tries, then `nixos-*`,
    newest first, those without tries left last."""
    def left(n):
        m = bo.ENTRY.fullmatch(n)
        return m.group(2) if m else None

    def base(n):
        return n.split("+")[0].removesuffix(".conf")
    first = [n for n in names if base(n) == preferred and left(n) != "0"]
    order = sorted(names, key=lambda n: (left(n) == "0", "zz-rescue" in n, [-int(x) for x in base(n).split("-v")[1:]]))
    return base((first or order)[0])


class Machine(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.esp, self.entries = self.tmp / "esp", self.tmp / "esp/loader/entries"
        self.entries.mkdir(parents=True)
        (self.esp / "k").write_text("kernel")
        self.units, self.ran = set(), []
        for name, value in (("LAST_GOOD", str(self.tmp / "profiles/last-good")), ("BOOTED", str(self.tmp / "booted")),
                            ("COUNTED", str(self.tmp / "counted")), ("active", lambda u: u in self.units)):
            p = patch.object(bo, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = patch.object(bo.subprocess, "run", self.run_cmd)
        p.start()
        self.addCleanup(p.stop)

    def run_cmd(self, cmd, **kw):
        self.ran.append(cmd[0])
        if "--set" in cmd:
            self.link(cmd[2], cmd[-1])

    def link(self, path, to):
        Path(path).parent.mkdir(exist_ok=True)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
        os.symlink(to, path)

    def version(self, n, counter="+3"):
        s = self.tmp / f"store/v{n}"
        s.mkdir(parents=True, exist_ok=True)
        (s / "init").write_text("")
        if counter is not None:
            (self.entries / f"nixos-v{n}{counter}.conf").write_text(f"title x\nlinux /k\noptions init={s}/init quiet\n")
        return str(s)

    def names(self):
        return sorted(os.listdir(self.entries))

    def call(self, *a):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bo.main(["x", *map(str, a)])
        return out.getvalue()


class Menu(Machine):
    def setUp(self):
        super().setUp()
        (self.entries / "nixos-zz-rescue.conf").write_text("linux /r\n")
        (self.entries / "previous-system.conf").write_text("efi /x\n")

    def test_the_version_that_started_comes_after_the_new_one(self):
        good = self.version(3)
        for n in range(4, 12):
            top = self.version(n)
        self.link(bo.LAST_GOOD, good)
        self.assertEqual(next_start([n.replace("v11+3", "v11+0-3") for n in self.names() if n.startswith("nixos")], "nixos-v11"), "nixos-v10")
        self.call("menu", self.esp, top, 3)
        self.assertEqual(self.names(), sorted(["nixos-v11+3.conf", "nixos-v3.conf", "nixos-zz-rescue.conf", "previous-system.conf",
                                               *(f"nixos-v{n}+0-0.conf" for n in range(4, 11))]))
        boot = [n for n in self.names() if n.startswith("nixos")]
        self.assertEqual(next_start(boot, "nixos-v11"), "nixos-v11")
        boot = [n.replace("v11+3", "v11+0-3") for n in boot]
        self.assertEqual(next_start(boot, "nixos-v11"), "nixos-v3")
        # the version that worked marked bad too: the rescue system, not one that never started
        boot = [n.replace("nixos-v3.conf", "nixos-v3+0-3.conf") for n in boot]
        self.assertEqual(next_start(boot, "nixos-v11"), "nixos-zz-rescue")
        self.call("menu", self.esp, top, 3)      # again: nothing changes
        self.assertIn("nixos-v11+3.conf", self.names())

    def test_an_older_one_that_started_wins_over_a_newer_one_that_did_too(self):
        """Gone back to 3 by hand, then a new version: 3 is what this machine runs."""
        good, top = self.version(3, ""), self.version(8)
        self.version(5, "")
        self.link(bo.LAST_GOOD, good)
        self.call("menu", self.esp, top, 3)
        self.assertEqual(next_start([n.replace("v8+3", "v8+0-3") for n in self.names() if n.startswith("nixos")], "nixos-v8"), "nixos-v3")

    def test_back_on_a_version_that_was_replaced_gives_it_its_tries(self):
        good, top = self.version(3, ""), self.version(5, "+0-0")
        self.version(6)
        self.link(bo.LAST_GOOD, good)
        self.call("menu", self.esp, top, 3)
        self.assertIn("nixos-v5+3.conf", self.names())
        self.assertIn("nixos-v6+0-0.conf", self.names())

    def test_used_up_tries_and_half_used_ones_stay(self):
        good, top = self.version(3, ""), self.version(6, "+1-2")
        self.version(5, "+0-3")
        self.link(bo.LAST_GOOD, good)
        self.call("menu", self.esp, top, 3)
        self.assertTrue({"nixos-v5+0-3.conf", "nixos-v6+1-2.conf"} <= set(self.names()))
        self.call("menu", self.esp, self.tmp / "store/v5", 3)
        self.assertIn("nixos-v5+0-3.conf", self.names())

    def test_without_a_version_that_started_every_one_keeps_its_tries(self):
        top = self.version(2)
        self.version(1)
        before = self.names()
        self.call("menu", self.esp, top, 3)
        self.link(bo.LAST_GOOD, self.version(9, None))     # one that isn't in the menu
        self.call("menu", self.esp, top, 3)
        good = self.version(1)
        self.link(bo.LAST_GOOD, good)
        (self.entries / "nixos-v1+3.conf").write_text(f"linux /gone\noptions init={good}/init\n")   # its kernel is missing
        self.call("menu", self.esp, top, 3)
        self.assertEqual(self.names(), before)


class LastGood(Machine):
    def good(self):
        return os.path.basename(os.path.realpath(bo.LAST_GOOD)) if os.path.exists(bo.LAST_GOOD) else ""

    def test_a_wrong_one_is_repaired(self):
        self.link(bo.BOOTED, self.version(3, None))
        self.link(bo.LAST_GOOD, self.version(10, None))
        (self.tmp / "counted").write_text("x")
        self.units = {"boot-complete.target"}
        self.assertIn("isn't what this machine started", self.call("proven"))
        self.assertEqual(self.good(), "v3")

    def test_a_start_that_was_not_counted_had_proven_itself(self):
        self.link(bo.BOOTED, self.version(3, None))
        self.call("proven")
        self.assertEqual(self.good(), "v3")

    def test_a_start_that_is_still_on_trial_changes_nothing(self):
        self.link(bo.LAST_GOOD, self.version(3, None))
        self.link(bo.BOOTED, self.version(4, None))
        (self.tmp / "counted").write_text("x")
        self.call("proven")
        self.assertEqual(self.good(), "v3")

    def test_an_installer_changes_nothing(self):
        self.call("proven")
        self.assertEqual((self.good(), self.ran), ("", []))


class Rescue(unittest.TestCase):
    """The rescue system's "another try" (nix/rescue-image.nix), run as it stands in the file."""

    def after(self, *names):
        text = (TOOL.parents[1] / "rescue-image.nix").read_text()
        part = text[text.index('if [ -d "$e" ] && [ "$n" -lt 3 ]'):text.index("sync; umount /run/treehouse-esp\n      done")]
        with tempfile.TemporaryDirectory() as d:
            e = Path(d) / "entries"
            e.mkdir()
            for n in (*names, "nixos-zz-rescue.conf", "previous-system.conf"):
                (e / n).write_text("")
            subprocess.run(["bash", "-eu", "-c", part.replace("/run/treehouse-esp", d)], env={**os.environ, "e": str(e), "n": "0"},
                           check=True, stdout=subprocess.DEVNULL)
            return sorted(n for n in os.listdir(e) if n.startswith("nixos-") and "zz" not in n)

    def test_only_when_no_version_is_left_and_only_those_that_were_tried(self):
        self.assertEqual(self.after("nixos-a+0-3.conf", "nixos-b+0-0.conf", "nixos-c+0-3.conf"),
                         ["nixos-a+1-0.conf", "nixos-b+0-0.conf", "nixos-c+1-0.conf"])
        for left in ("nixos-good.conf", "nixos-new+2-1.conf"):     # the rescue system was picked by hand
            self.assertEqual(self.after("nixos-a+0-3.conf", left), sorted(["nixos-a+0-3.conf", left]))


if __name__ == "__main__":
    unittest.main()
