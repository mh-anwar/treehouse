"""The modern tools sharedbox-tools installs on top of the system's packages, and the profile that decides which. No root,
no network: subprocess is patched."""
import argparse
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

loader = importlib.machinery.SourceFileLoader("base_tools", str(LIB / "sharedbox-tools"))
tools = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(tools)


class Tools(unittest.TestCase):
    def test_profiles(self):
        self.assertEqual(tools.sb.tools_profile({}), "full")
        self.assertEqual(tools.sb.tools_profile({"TOOLS_PROFILE": "Minimal"}), "minimal")
        self.assertEqual(tools.sb.tools_profile({"TOOLS_PROFILE": "typo"}), "full")

    def test_system_packages_are_refused_with_where_they_come_from(self):
        for fn in (tools.cmd_add, tools.cmd_remove):
            with self.assertRaisesRegex(SystemExit, "treehouse-packages.json"):
                fn({}, argparse.Namespace(kind="pkg", names=["jq"]))

    def test_modern_tools_only_in_full(self):
        self.assertTrue(tools.sb.modern_tools_on({}))
        self.assertFalse(tools.sb.modern_tools_on({"TOOLS_PROFILE": "minimal"}))
        self.assertFalse(tools.sb.modern_tools_on({"TOOLS_MODERN": "0"}))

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
        self.assertEqual(uv[0][uv[0].index("--python") + 1], os.path.realpath(sys.executable))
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


if __name__ == "__main__":
    unittest.main()
