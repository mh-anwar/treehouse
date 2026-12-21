"""The shared base package list (sbdistro.BASE_PACKAGES), its nightly top-up in sharedbox-tools, apt's one-by-one
retry, and copying requested packages between machines (sbfed.build_roster / plan_packages). No root, no network:
the package manager and subprocess are patched."""
import importlib.machinery
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import sbtestenv  # noqa: E402,F401

LIB = Path(__file__).resolve().parents[1] / "lib"
sys.path.insert(0, str(LIB))
import sbdistro  # noqa: E402
import sbfed  # noqa: E402

loader = importlib.machinery.SourceFileLoader("base_tools", str(LIB / "sharedbox-tools"))
tools = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(tools)

NOW = 1_800_000_000


class BaseList(unittest.TestCase):
    def test_no_duplicates_and_valid_names(self):
        names = sbdistro.base_packages()
        self.assertEqual(len(names), len(set(names)))
        for n in names:
            self.assertRegex(n, sbdistro.PKG_NAME_RE)

    def test_every_base_package_has_an_arch_name(self):
        missing = [n for n in sbdistro.base_packages() if n not in sbdistro.DEB_TO_ARCH]
        self.assertEqual(missing, [], "add these to DEB_TO_ARCH so Arch machines get the same tools")

    def test_covers_what_agents_reported_missing(self):
        names = set(sbdistro.base_packages())
        for n in ("gh", "python3-pytest", "imagemagick", "libwebkit2gtk-4.1-dev", "libgtk-3-dev",
                  "fonts-noto-color-emoji", "ffmpeg", "pandoc", "texlive-latex-extra"):
            self.assertIn(n, names)

    def test_system_packages_includes_base_unless_off(self):
        with patch.object(tools.distro, "current", return_value="debian"), \
                patch.object(tools, "pkg_extras", return_value=["restic"]):
            on = tools.system_packages({"TOOLS_APT": "git mine", "TOOLS_BROWSER_DEPS": "0"})
            off = tools.system_packages({"TOOLS_APT": "git mine", "TOOLS_BROWSER_DEPS": "0", "TOOLS_PROFILE": "off"})
        self.assertIn("libgtk-3-dev", on)
        self.assertIn("mine", on)
        self.assertIn("restic", on)
        self.assertEqual(on.count("git"), 1)
        self.assertEqual(off, ["git", "mine", "restic"])

    def test_profiles(self):
        full, minimal = sbdistro.base_packages("full"), sbdistro.base_packages("minimal")
        self.assertTrue(set(minimal) < set(full))
        self.assertIn("git", minimal)
        self.assertNotIn("libgtk-3-dev", minimal)
        self.assertEqual(sbdistro.base_packages("off"), [])
        self.assertEqual(tools.profile({}), "full")
        self.assertEqual(tools.profile({"TOOLS_PROFILE": "Minimal"}), "minimal")
        self.assertEqual(tools.profile({"TOOLS_PROFILE": "typo"}), "full")
        with patch.object(tools.distro, "current", return_value="debian"), \
                patch.object(tools, "pkg_extras", return_value=[]):
            m = tools.system_packages({"TOOLS_PROFILE": "minimal", "TOOLS_BROWSER_DEPS": "0"})
        self.assertEqual(m, minimal)

    def test_modern_tools_only_in_full(self):
        self.assertTrue(tools.modern_on({}))
        self.assertFalse(tools.modern_on({"TOOLS_PROFILE": "minimal"}))
        self.assertFalse(tools.modern_on({"TOOLS_MODERN": "0"}))

    def test_modern_install_commands(self):
        ran = []
        with patch.object(tools, "run", side_effect=lambda cmd, dry, env=None, check=True: ran.append((cmd, env)) or 0), \
                patch.object(tools.shutil, "which", side_effect=lambda b, **k: "/usr/local/bin/" + b), \
                patch.object(tools.os, "makedirs"), patch.object(tools, "unshadow"), \
                patch.object(tools, "smoke", return_value=[]) as smoke, \
                patch.object(tools, "modern_cutoff", return_value="2030-01-01T00:00:00Z"):
            out = tools.modern_install({}, False, update=True)
        npm = [c for c, e in ran if c[0] == "npm"]
        # bun and ast-grep keep their install scripts (they place the platform's binary); the rest never run any
        self.assertEqual([("--ignore-scripts" in c, [a for a in c if "@" in a[1:]]) for c in npm],
                         [(False, ["bun@1", "@ast-grep/cli@0"]), (True, ["pnpm@10", "@biomejs/biome@2", "oxlint@1"])])
        self.assertTrue(all("--before=2030-01-01T00:00:00Z" in c for c in npm))
        self.assertFalse(any("latest" in a for c in npm for a in c))
        uv = [c for c, e in ran if "tool" in c]
        self.assertEqual([c[-1] for c in uv], tools.MODERN_UV)
        self.assertIn("--upgrade", uv[0])
        self.assertEqual(uv[0][uv[0].index("--exclude-newer") + 1], "2030-01-01T00:00:00Z")
        self.assertEqual(uv[0][uv[0].index("--python") + 1], "/usr/bin/python3")
        env = [e for c, e in ran if "tool" in c][0]
        self.assertEqual((env["UV_TOOL_DIR"], env["UV_TOOL_BIN_DIR"]), (tools.UV_TOOLS_DIR, "/usr/local/bin"))
        self.assertEqual(smoke.call_args[0][0], list(tools.MODERN_BINS + tools.MODERN_UV_BINS))
        self.assertIn("duckdb-cli", out)

    def test_modern_cutoff_is_days_back(self):
        self.assertEqual(tools.modern_cutoff(1_000_000 + 3 * 86400), "1970-01-12T13:46:40Z")

    def test_modern_install_reports_failures(self):
        common = dict(dry=False)
        with patch.object(tools.shutil, "which", side_effect=lambda b, **k: "/x/" + b), \
                patch.object(tools.os, "makedirs"), patch.object(tools, "unshadow"):
            # npm failing leaves the old files in place, so only the exit code tells
            with patch.object(tools, "run", side_effect=lambda cmd, *a, **k: 1 if cmd[0] == "npm" else 0), \
                    patch.object(tools, "smoke", return_value=[]):
                with self.assertRaisesRegex(RuntimeError, "npm \\(bun"):
                    tools.modern_install({}, **common)
                with patch.object(tools, "npm_extras_pinned", return_value=["left-pad@1.3.0"]):
                    with self.assertRaisesRegex(RuntimeError, "npm install failed"):
                        tools.npm_extras_install(False)
            with patch.object(tools, "run", return_value=0), \
                    patch.object(tools, "smoke", return_value=["bun (`--version` exit 1: boom)"]):
                with self.assertRaisesRegex(RuntimeError, "bun"):
                    tools.modern_install({}, **common)

    def test_modern_install_without_uv(self):
        with patch.object(tools, "run", return_value=0), patch.object(tools, "unshadow"), \
                patch.object(tools.shutil, "which", side_effect=lambda b, **k: None if b == "uv" else "/x/" + b), \
                patch.object(tools, "smoke", return_value=[]) as smoke:
            tools.modern_install({"TOOLS_UV": "0"}, False)  # uv turned off: skipped, not a nightly failure
            self.assertEqual(smoke.call_args[0][0], list(tools.MODERN_BINS))
            tools.modern_install({}, True)  # a dry run on a fresh machine: uv comes later in the same install
            with self.assertRaisesRegex(RuntimeError, "uv missing"):
                tools.modern_install({}, False)

    def test_smoke_runs_each_command(self):
        with patch.object(tools.shutil, "which", side_effect=lambda b, path=None: None if b == "gone" else "/x/" + b), \
                patch.object(tools.os, "geteuid", return_value=1000), \
                patch.object(tools.subprocess, "run",
                             side_effect=lambda cmd, **k: subprocess.CompletedProcess(
                                 cmd, int(cmd[0] == "/x/bad"), "", "no")):
            self.assertEqual(tools.smoke(["ok", "bad", "gone"], False),
                             ["bad (`--version` exit 1: no)", "gone (missing)"])
        self.assertEqual(tools.smoke(["gone"], True), [])

    def test_unshadow_removes_npm_and_uv_links_that_hide_system_commands(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            pre, uvd, sysbin, opt = (os.path.join(d, x) for x in ("local", "uv-tools", "usrbin", "opt"))
            pkg = os.path.join(pre, "lib", "node_modules", "@ast-grep", "cli")
            for x in (pkg, os.path.join(pre, "bin"), sysbin, os.path.join(uvd, "t", "bin"), opt):
                os.makedirs(x)
            for f in (os.path.join(pkg, "sg"), os.path.join(pkg, "ast-grep"), os.path.join(uvd, "t", "bin", "cal"),
                      os.path.join(opt, "npm"), os.path.join(sysbin, "sg"), os.path.join(sysbin, "cal"),
                      os.path.join(sysbin, "npm"), os.path.join(sysbin, "box")):
                Path(f).write_text("")
            bin_ = os.path.join(pre, "bin")
            os.symlink("../lib/node_modules/@ast-grep/cli/sg", os.path.join(bin_, "sg"))
            os.symlink("../lib/node_modules/@ast-grep/cli/ast-grep", os.path.join(bin_, "ast-grep"))
            os.symlink(os.path.join(uvd, "t", "bin", "cal"), os.path.join(bin_, "cal"))
            os.symlink(os.path.join(opt, "npm"), os.path.join(bin_, "npm"))  # a deliberate override: stays
            Path(bin_, "box").write_text("")  # not a link: stays
            with patch.object(tools, "NPM_PREFIX", pre), patch.object(tools, "UV_TOOLS_DIR", uvd), \
                    patch.object(tools, "SYSTEM_BIN_DIRS", (sysbin,)):
                self.assertEqual(tools.unshadow(dry=True), ["cal", "sg"])
                self.assertTrue(os.path.lexists(os.path.join(bin_, "sg")))
                self.assertEqual(tools.unshadow(dry=False), ["cal", "sg"])
            self.assertEqual(sorted(os.listdir(bin_)), ["ast-grep", "box", "npm"])

    def test_node_npmrc(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            tools.node_npmrc(d)
            self.assertIn("prefix=${HOME}/.local", Path(d, "etc", "npmrc").read_text())
            tools.node_npmrc(d)  # already right: untouched
    def test_debian_name_links(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            usr, local, other = (os.path.join(d, x) for x in ("usr", "local", "sbin"))
            for x in (usr, local, other):
                os.makedirs(x)
            Path(usr, "fdfind").write_text("")
            Path(usr, "batcat").write_text("")
            Path(other, "bat").write_text("")  # something else already answers to `bat`: leave it alone
            real_join = os.path.join
            with patch.object(tools, "SHIM_DIR", local), patch.object(tools, "SYSTEM_BIN_DIRS", (other,)), \
                    patch.object(tools.os.path, "join",
                                 side_effect=lambda a, *b: real_join(usr if a == "/usr/bin" else a, *b)):
                self.assertEqual(tools.debian_name_links(dry=False), ["fd -> fdfind"])
                self.assertEqual(tools.debian_name_links(dry=False), [])  # already there
            self.assertEqual(os.readlink(real_join(local, "fd")), real_join(usr, "fdfind"))
            self.assertFalse(os.path.lexists(real_join(local, "bat")))

    def test_top_up_installs_only_missing(self):
        calls = []
        with patch.object(tools.distro, "current", return_value="debian"), \
                patch.object(tools, "pkg_extras", return_value=[]), \
                patch.object(tools.distro, "installed_set", return_value={"git", "curl"}), \
                patch.object(tools.distro, "install", side_effect=lambda p, dry: calls.append(p)):
            msg = tools.pkg_top_up({"TOOLS_APT": "git curl", "TOOLS_BROWSER_DEPS": "0", "TOOLS_PROFILE": "off"})
            self.assertEqual(msg, "all installed")
            self.assertEqual(calls, [])
            tools.pkg_top_up({"TOOLS_APT": "git curl jq", "TOOLS_BROWSER_DEPS": "0", "TOOLS_PROFILE": "off"})
        self.assertEqual(calls, [["jq"]])

    def test_top_up_reports_failure(self):
        def boom(p, dry):
            raise subprocess.CalledProcessError(100, ["apt-get", "install", "jq"])
        with patch.object(tools.distro, "current", return_value="debian"), \
                patch.object(tools, "pkg_extras", return_value=[]), \
                patch.object(tools.distro, "installed_set", return_value={"git"}), \
                patch.object(tools.distro, "install", side_effect=boom):
            with self.assertRaises(RuntimeError):
                tools.pkg_top_up({"TOOLS_APT": "git jq", "TOOLS_BROWSER_DEPS": "0", "TOOLS_PROFILE": "off"})


class AptRetry(unittest.TestCase):
    def test_one_bad_package_does_not_block_the_rest(self):
        ran = []

        def fake_run(cmd, dry, env=None, check=True):
            pkgs = [c for c in cmd if not c.startswith("-") and c not in ("apt-get", "install")
                    and "=" not in c and "::" not in c]
            ran.append(pkgs)
            return 100 if "broken" in pkgs else 0
        with patch.object(sbdistro, "available", side_effect=lambda p, fam=None: p), \
                patch.object(sbdistro, "_run", side_effect=fake_run):
            with self.assertRaises(subprocess.CalledProcessError) as cm:
                sbdistro.install(["a", "broken", "b"], fam="debian")
        self.assertEqual(ran, [["a", "broken", "b"], ["a"], ["broken"], ["b"]])
        self.assertEqual(cm.exception.cmd[-1:], ["broken"])

    def test_all_good_is_one_transaction(self):
        ran = []
        with patch.object(sbdistro, "available", side_effect=lambda p, fam=None: p), \
                patch.object(sbdistro, "_run", side_effect=lambda cmd, dry, env=None, check=True: ran.append(cmd) or 0):
            sbdistro.install(["a", "b"], fam="debian")
        self.assertEqual(len(ran), 1)


class RefreshLists(unittest.TestCase):
    def test_waits_for_the_lists_lock(self):
        # right after a cloud VM boots apt-daily holds the lists lock: apt-get update fails at once, so it is retried
        import tempfile
        busy = subprocess.CompletedProcess([], 100, "", "E: Could not get lock /var/lib/apt/lists/lock. It is held "
                                           "by process 812 (apt-get)\nE: Unable to lock directory /var/lib/apt/lists/\n")
        with tempfile.TemporaryDirectory() as lists, \
                patch.object(sbdistro.subprocess, "run", side_effect=[busy, busy,
                             subprocess.CompletedProcess([], 0, "", "")]) as run, \
                patch.object(sbdistro.time, "sleep"):
            self.assertTrue(sbdistro.refresh_lists(fam="debian", lists=lists, wait=60, pause=1))
            self.assertEqual(run.call_count, 3)
            with patch.object(sbdistro.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 100, "", "E: Failed to fetch http://archive.example.net\n")) as run2:
                self.assertFalse(sbdistro.refresh_lists(fam="debian", lists=lists, wait=60, pause=1))
                self.assertEqual(run2.call_count, 1)   # other errors aren't retried

class FedPackages(unittest.TestCase):
    def roster(self, box, names, family="debian", ts=NOW):
        doc = sbfed.build_roster(box, "secondary", {}, 1, ts, packages={"family": family, "names": names})
        return doc

    def test_roster_carries_valid_names_only(self):
        doc = self.roster("a", ["ffmpeg", "-rf", "ffmpeg", "Bad Name", "libx264-dev"])
        self.assertEqual(doc["packages"], {"family": "debian", "names": ["ffmpeg", "libx264-dev"]})
        self.assertNotIn("packages", sbfed.build_roster("a", "primary", {}, 1, NOW))
        self.assertNotIn("packages", sbfed.build_roster("a", "primary", {}, 1, NOW,
                                                        packages={"family": "gentoo", "names": ["x"]}))

    def test_plan_unions_peers_skips_installed_other_distro_and_stale(self):
        docs = {"a": self.roster("a", ["ffmpeg", "redis-server"]),
                "b": self.roster("b", ["ffmpeg", "texlive-latex-extra"]),
                "c": self.roster("c", ["github-cli"], family="arch"),
                "d": self.roster("d", ["old-thing"], ts=NOW - 3 * 86400)}
        todo, blocked = sbfed.plan_packages(docs, "debian", {"redis-server"}, {}, NOW)
        self.assertEqual(todo, ["ffmpeg", "texlive-latex-extra"])
        self.assertEqual(blocked, [])

    def test_plan_never_and_failed_retry(self):
        docs = {"a": self.roster("a", ["sudo", "ffmpeg", "unrar"])}
        todo, blocked = sbfed.plan_packages(docs, "debian", set(), {"unrar": NOW - 3600}, NOW, never=["sudo"])
        self.assertEqual(todo, ["ffmpeg"])
        self.assertEqual(blocked, ["sudo"])
        todo, _ = sbfed.plan_packages(docs, "debian", set(), {"unrar": NOW - 2 * 86400}, NOW, never=["sudo"])
        self.assertEqual(todo, ["ffmpeg", "unrar"])

    def test_plan_ignores_garbage(self):
        docs = {"a": {"ts": NOW, "packages": {"family": "debian", "names": ["--force", 5, "ok"]}},
                "b": {"ts": NOW, "packages": "nope"}, "c": {"ts": NOW}}
        todo, _ = sbfed.plan_packages(docs, "debian", set(), {}, NOW)
        self.assertEqual(todo, ["ok"])


if __name__ == "__main__":
    unittest.main()
