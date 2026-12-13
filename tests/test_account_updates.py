"""Nightly toolchain updates in sharedbox-tools: each account's own Rust/uv/pipx (account_updates) and the
official Go (go_latest, release_install). No network and no root: accounts, /proc, downloads and subprocess
are patched or kept inside a temp folder."""
import hashlib
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import pwd
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(__file__))
import sbtestenv  # noqa: E402,F401

LIB = Path(__file__).resolve().parents[1] / "lib"
loader = importlib.machinery.SourceFileLoader("acct_tools", str(LIB / "sharedbox-tools"))
tools = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(tools)

RUST_OUT = ("info: syncing channel updates for 'stable-x86_64-unknown-linux-gnu'\n\n"
            "  stable-x86_64-unknown-linux-gnu updated - rustc 1.100.1 (20ddd0171 2026-11-25) "
            "(from rustc 1.99.1 (58cf8f9c3 2026-10-13))\n")
TC = "-x86_64-unknown-linux-gnu"


class AccountUpdates(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.homes = {}
        for name, uid, dirs in (
                ("ann", 2001, [".rustup/toolchains/stable" + TC, ".rustup/toolchains/1.85.0" + TC,
                               ".local/share/uv/tools/ruff", ".local/share/uv/python/cpython-3.12.16" + TC]),
                ("bob", 2002, [".rustup/toolchains/stable" + TC, ".local/share/pipx/venvs/black"]),
                ("cat", 2003, [".rustup/toolchains/nightly-2026-01-01" + TC]),
                ("dan", 2004, [])):
            home = os.path.join(self.tmp.name, name)
            os.makedirs(home)
            for d in dirs:
                os.makedirs(os.path.join(home, d))
            self.homes[uid] = pwd.struct_passwd((name, "x", uid, uid, "", home, "/bin/bash"))
        self.events = []

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_channel_toolchains_count(self):
        home = os.path.join(self.tmp.name, "x")
        for c in ("stable", "beta", "nightly", "nightly-2026-01-01", "1.85.0"):
            os.makedirs(os.path.join(home, ".rustup", "toolchains", c + TC))
        self.assertEqual(tools.rust_channels(home), ["beta" + TC, "nightly" + TC, "stable" + TC])
        self.assertEqual(tools.rust_channels(os.path.join(self.tmp.name, "nobody")), [])

    def run_updates(self, busy, cfg=None):
        calls = []

        def fake_run(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, RUST_OUT if cmd[-2] == "update" else "", "")
        accounts = {p.pw_name: (uid, None) for uid, p in self.homes.items()}
        with patch.object(tools.sb, "limited_accounts", return_value=accounts), \
                patch.object(tools.pwd, "getpwuid", side_effect=lambda u: self.homes[u]), \
                patch.object(tools, "account_processes", return_value=busy), \
                patch.object(tools.shutil, "which", side_effect=lambda n, path=None: f"/usr/bin/{n}"), \
                patch.object(tools.sb, "log_event", autospec=True,
                             side_effect=lambda *a, **k: self.events.append((a, k))), \
                patch.object(tools.subprocess, "run", side_effect=fake_run):
            tools.account_updates(cfg or {}, False)
        return [(c[1], c[5:]) for c in calls]   # (--reuid=..., [exe, args...])

    def test_each_kind_runs_as_its_account_and_busy_ones_wait(self):
        calls = self.run_updates(busy={2002: [("cargo", [])]})   # bob is building Rust: his Rust waits, pipx doesn't
        self.assertEqual(calls, [
            ("--reuid=2001", ["/usr/bin/rustup", "update", "--no-self-update"]),
            ("--reuid=2001", ["/usr/bin/uv", "tool", "upgrade", "--all"]),
            ("--reuid=2001", ["/usr/bin/uv", "python", "upgrade"]),
            ("--reuid=2002", ["/usr/bin/pipx", "upgrade-all"]),
        ])   # cat has only a pinned nightly, dan has nothing
        self.assertEqual(self.events[0][0], ("account_tools_updated", "ann"))
        self.assertIn("1.100.1", self.events[0][1]["changes"][0])

    def test_only_what_an_upgrade_replaces_counts_as_busy(self):
        home = self.homes[2001].pw_dir
        tools_dir = os.path.join(home, ".local/share/uv/tools")
        uv_rule = tools.account_plan("uv", home)[1]
        server = ("uv", ["/usr/local/bin/uv", "/usr/local/bin/uv"])   # `uv run server.py`, up for days
        venv_py = ("python3", [f"{tools_dir}/ruff/bin/python", f"{home}/.local/bin/black"])
        native = ("ruff", [f"{tools_dir}/ruff/bin/ruff"])
        look_alike = ("python3", [f"{tools_dir}-old/x/bin/python"])
        self.assertIsNone(tools.busy_with([server, look_alike], uv_rule))
        self.assertEqual(tools.busy_with([server, venv_py], uv_rule), "python")
        self.assertEqual(tools.busy_with([native], uv_rule), "ruff")
        self.assertEqual(tools.busy_with([("rustc", [])], tools.account_plan("rust", home)[1]), "rustc")

    def test_one_accounts_error_does_not_stop_the_others(self):
        with patch.object(tools, "updated_lines", side_effect=[RuntimeError("boom")] + [[]] * 10):
            calls = self.run_updates(busy={})
        self.assertIn(("--reuid=2002", ["/usr/bin/pipx", "upgrade-all"]), calls)

    def test_kinds_can_be_turned_off(self):
        self.assertEqual(self.run_updates(busy={}, cfg={"TOOLS_ACCOUNT_UPDATES": "pipx"}),
                         [("--reuid=2002", ["/usr/bin/pipx", "upgrade-all"])])
        self.assertEqual(self.run_updates(busy={}, cfg={"TOOLS_ACCOUNT_UPDATES": ""}), [])


def go_release(version, stable=True, arch="amd64", sha="a" * 64):
    return {"version": version, "stable": stable,
            "files": [{"filename": f"{version}.linux-{arch}.tar.gz", "os": "linux", "arch": arch,
                       "kind": "archive", "sha256": sha},
                      {"filename": f"{version}.src.tar.gz", "os": "", "arch": "", "kind": "source",
                       "sha256": "b" * 64}]}


class Go(unittest.TestCase):
    RELEASES = [go_release("go1.28rc1", stable=False), go_release("go1.27.5"), go_release("go1.27"),
                go_release("go1.26.12"), go_release("go1.26.9"), go_release("go1.27.6", arch="arm64")]

    def test_picks_the_newest_stable_in_the_line(self):
        with patch.object(tools.platform, "machine", return_value="x86_64"):
            self.assertEqual(tools.go_latest("latest", self.RELEASES)[0], "1.27.5")
            self.assertEqual(tools.go_latest("1.26", self.RELEASES),
                             ("1.26.12", "https://go.dev/dl/go1.26.12.linux-amd64.tar.gz", "a" * 64))
            with self.assertRaises(RuntimeError):
                tools.go_latest("1.2", self.RELEASES)   # 1.2 is not 1.26

    def test_setting(self):
        for v, want in (("latest", "latest"), (" 1.26 ", "1.26"), ("", ""), ("0", ""), ("1.26.3", ""),
                        (None, "latest")):
            self.assertEqual(tools.go_line({} if v is None else {"TOOLS_GO": v}), want, v)

    def test_release_install_checks_switches_and_keeps_one_before(self):
        with tempfile.TemporaryDirectory() as d:
            root, bindir = os.path.join(d, "go"), os.path.join(d, "bin")
            os.makedirs(bindir)

            def tarball(ver):
                script = f'#!/bin/sh\necho "go version go{ver} linux/amd64"\n'.encode()
                buf = io.BytesIO()
                with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                    for name, data in (("go/bin/go", script), ("go/bin/gofmt", b"#!/bin/sh\n")):
                        ti = tarfile.TarInfo(name)
                        ti.size, ti.mode = len(data), 0o755
                        tf.addfile(ti, io.BytesIO(data))
                return buf.getvalue()

            def install(ver, body=None, sha=None):
                body = body or tarball(ver)
                with patch.object(tools, "http_get", return_value=io.BytesIO(body)), \
                        patch.object(tools, "link_bins") as link:
                    tools.release_install("Go", root, ver, "https://x/go.tgz", sha or hashlib.sha256(body).hexdigest(),
                                          "go", tools.GO_MAX,
                                          ("bin/go", ["version"], lambda o: o.startswith(f"go version go{ver} ")),
                                          tools.GO_BINS, False)
                    link.assert_called_once()

            for v in ("1.26.11", "1.26.12", "1.27.5"):
                install(v)
            self.assertEqual(os.readlink(os.path.join(root, "current")), os.path.join(root, "v1.27.5"))
            self.assertEqual(sorted(n for n in os.listdir(root) if n.startswith("v")), ["v1.26.12", "v1.27.5"])
            with self.assertRaisesRegex(RuntimeError, "checksum"):
                install("1.27.6", sha="0" * 64)
            with self.assertRaisesRegex(RuntimeError, "said"):
                install("1.27.6", body=tarball("1.27.4"))   # says another version: refused
            self.assertEqual(os.readlink(os.path.join(root, "current")), os.path.join(root, "v1.27.5"))


if __name__ == "__main__":
    unittest.main()
