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
                patch.object(tools.shutil, "which", side_effect=lambda b: "/usr/local/bin/" + b), \
                patch.object(tools.os, "makedirs"), patch.object(tools, "npm_unshadow"):
            out = tools.modern_install({}, False, update=True)
        self.assertIn("@biomejs/biome@latest", ran[0][0])
        self.assertNotIn("--ignore-scripts", ran[0][0])
        uv = [c for c, e in ran if "tool" in c]
        self.assertEqual([c[-1] for c in uv], tools.MODERN_UV)
        self.assertIn("--upgrade", uv[0])
        self.assertEqual(uv[0][uv[0].index("--python") + 1], "/usr/bin/python3")
        env = [e for c, e in ran if "tool" in c][0]
        self.assertEqual((env["UV_TOOL_DIR"], env["UV_TOOL_BIN_DIR"]), (tools.UV_TOOLS_DIR, "/usr/local/bin"))
        self.assertIn("ruff", out)

    def test_modern_install_reports_missing(self):
        with patch.object(tools, "run", return_value=0), \
                patch.object(tools.shutil, "which", side_effect=lambda b: None if b == "bun" else "/x/" + b), \
                patch.object(tools.os, "makedirs"), patch.object(tools, "npm_unshadow"):
            with self.assertRaisesRegex(RuntimeError, "bun"):
                tools.modern_install({}, False)

    def test_npm_unshadow_removes_links_that_hide_system_commands(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            pre, sysbin = os.path.join(d, "local"), os.path.join(d, "usrbin")
            pkg = os.path.join(pre, "lib", "node_modules", "@ast-grep", "cli")
            os.makedirs(pkg)
            os.makedirs(os.path.join(pre, "bin"))
            os.makedirs(sysbin)
            Path(pkg, "package.json").write_text('{"bin": {"sg": "sg", "ast-grep": "ast-grep", "../x": "x"}}')
            Path(sysbin, "sg").write_text("")
            for b in ("sg", "ast-grep"):
                os.symlink(f"../lib/node_modules/@ast-grep/cli/{b}", os.path.join(pre, "bin", b))
            with patch.object(tools, "NPM_PREFIX", pre), patch.object(tools, "SYSTEM_BIN_DIRS", (sysbin,)):
                self.assertEqual(tools.npm_unshadow(["@ast-grep/cli@latest"], dry=True), ["sg"])
                self.assertTrue(os.path.lexists(os.path.join(pre, "bin", "sg")))
                self.assertEqual(tools.npm_unshadow(["@ast-grep/cli@latest", "not-installed"], dry=False), ["sg"])
            self.assertFalse(os.path.lexists(os.path.join(pre, "bin", "sg")))
            self.assertTrue(os.path.lexists(os.path.join(pre, "bin", "ast-grep")))

    def test_modern_install_reports_failed_npm(self):
        # npm failing leaves the old binaries in place, so `which` alone would call it a success
        with patch.object(tools, "run", side_effect=lambda cmd, *a, **k: 1 if cmd[0] == "npm" else 0), \
                patch.object(tools.shutil, "which", side_effect=lambda b: "/x/" + b), \
                patch.object(tools.os, "makedirs"), patch.object(tools, "npm_unshadow"):
            with self.assertRaisesRegex(RuntimeError, "npm failed"):
                tools.modern_install({}, False)
            with patch.object(tools, "npm_extras_pinned", return_value=["left-pad@1.3.0"]):
                with self.assertRaisesRegex(RuntimeError, "npm install failed"):
                    tools.npm_extras_install(False)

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
