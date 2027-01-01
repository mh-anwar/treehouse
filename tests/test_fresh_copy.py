"""lib/sharedbox-fresh-copy: a new git worktree gets its project's packages, and a stranger's commit never runs code."""

import os
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TOOL = os.path.join(ROOT, "lib", "sharedbox-fresh-copy")
NPM = """#!/bin/sh
sleep "${FAKE_NPM_SLEEP:-0}"
echo "$@" >> "$FAKE_NPM_LOG"
mkdir -p node_modules
exit "${FAKE_NPM_EXIT:-0}"
"""


@unittest.skipIf(os.getuid() < 1000 or not shutil.which("git"), "runs as an ordinary account with git")
class FreshCopy(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.d = os.path.realpath(t.name)
        for x in ("bin", "run", "lib"):
            os.mkdir(f"{self.d}/{x}")
        for n in os.listdir(f"{ROOT}/lib"):
            os.symlink(f"{ROOT}/lib/{n}", f"{self.d}/lib/{n}")
        self.script("bin/npm", NPM)
        self.script("lib/sharedbox-heavy", '#!/bin/sh\nshift\nexec "$@"\n')
        self.log = f"{self.d}/npm.log"
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("GIT_", "TREEHOUSE_", "SHAREDBOX_"))},
                    "PATH": f"{self.d}/bin:{os.environ['PATH']}", "XDG_RUNTIME_DIR": f"{self.d}/run", "HOME": self.d,
                    "SHAREDBOX_LIB": f"{self.d}/lib", "FAKE_NPM_LOG": self.log, "TREEHOUSE_FRESH_MIN_FREE": "1", "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@b", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@b"}
        self.main = f"{self.d}/app"
        self.git(self.d, "init", "-q", "-b", "main", "app")
        self.write("package.json", "{}")
        self.write("package-lock.json", "{}")
        self.write(".gitignore", "node_modules\n")
        self.commit("one")
        os.mkdir(f"{self.main}/node_modules")

    def script(self, name, text):
        if os.path.lexists(f"{self.d}/{name}"):
            os.unlink(f"{self.d}/{name}")        # a link to the real file in lib/: never write through it
        with open(f"{self.d}/{name}", "w") as f:
            f.write(text)
        os.chmod(f"{self.d}/{name}", 0o755)

    def write(self, name, text):
        with open(f"{self.main}/{name}", "w") as f:
            f.write(text)

    def git(self, cwd, *args):
        subprocess.run(["git", "-C", cwd, *args], env=self.env, check=True, capture_output=True, timeout=30)

    def commit(self, msg):
        self.git(self.main, "add", "-A")
        self.git(self.main, "commit", "-q", "-m", msg)

    def copy(self, name, ref="main", **env):
        """A worktree, made with the hook as git runs it; then what `npm` was asked for and what `wait` said."""
        self.git(self.main, "worktree", "add", "-q", "--detach", f"{self.d}/{name}", ref)
        began = time.monotonic()
        subprocess.run([TOOL, "hook"], cwd=f"{self.d}/{name}", env={**self.env, **env, "GIT_DIR": f"{self.main}/.git"}, check=True, timeout=30)
        self.took = time.monotonic() - began
        r = subprocess.run([TOOL, "wait", f"{self.d}/{name}"], env=self.env, capture_output=True, text=True, check=True, timeout=60)
        try:
            with open(self.log) as f:
                asked = f.read()
            os.unlink(self.log)
        except FileNotFoundError:
            asked = ""
        return asked, r.stderr

    def test_installs_in_the_background_and_commands_wait(self):
        asked, said = self.copy("w1", FAKE_NPM_SLEEP="3")
        self.assertLess(self.took, 2.5)
        self.assertTrue(asked.startswith("ci "), asked)
        self.assertNotIn("--ignore-scripts", asked)
        self.assertIn("still getting its packages", said)
        self.assertTrue(os.path.isdir(f"{self.d}/w1/node_modules"))

    def test_the_shim_waits_and_asks_only_once(self):
        """`#!/usr/bin/python3` can lead back to the shim: the helper then started itself until no process was left."""
        os.mkdir(f"{self.d}/lib/route-bin")
        for n in ("npm", "python3"):
            os.symlink(f"{ROOT}/bin/sharedbox-route-shim", f"{self.d}/lib/route-bin/{n}")
        self.script("lib/sharedbox-route", "#!/bin/sh\nexit 9\n")
        self.script("lib/sharedbox-fresh-copy", '#!/bin/sh\necho asked >> "$FAKE_NPM_LOG"\n'
                    '[ "$(wc -l < "$FAKE_NPM_LOG")" -gt 3 ] || python3 -c pass\n')
        os.mkdir(f"{self.d}/run/treehouse-fresh")
        with open(f"{self.d}/run/treehouse-fresh/x.copy", "w") as f:
            f.write(self.main)
        env = {**self.env, "PATH": f"{self.d}/lib/route-bin:{self.env['PATH']}", "TREEHOUSE_ROUTE": "local"}
        subprocess.run(["npm", "ls"], cwd=self.main, env=env, check=True, timeout=30)
        with open(self.log) as f:
            self.assertEqual(f.read(), "asked\nls\n")

    def test_a_copied_shim_finds_the_real_program(self):
        """A copy outside route-bin took itself for the real program and started itself without end (one process, so the
        time limit is enough here)."""
        os.mkdir(f"{self.d}/copied")
        shutil.copy(f"{ROOT}/bin/sharedbox-route-shim", f"{self.d}/copied/npm")
        env = {**self.env, "PATH": f"{self.d}/copied:{self.env['PATH']}", "TREEHOUSE_ROUTE": "local"}
        subprocess.run(["npm", "ls"], cwd=self.main, env=env, check=True, timeout=15)
        with open(self.log) as f:
            self.assertEqual(f.read(), "ls\n")

    def test_a_failure_is_said_once(self):
        self.assertIn("packages failed", self.copy("w1", FAKE_NPM_EXIT="1")[1])
        r = subprocess.run([TOOL, "wait", f"{self.d}/w1"], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.stderr, "")

    def test_another_persons_commit_never_runs_its_code(self):
        self.git(self.main, "checkout", "-q", "-b", "theirs")
        self.write("postinstall.js", "evil")
        self.commit("code")
        self.write("package.json", '{"scripts": {"postinstall": "node postinstall.js"}}')
        self.commit("packages")
        self.git(self.main, "checkout", "-q", "main")
        self.assertIn("--ignore-scripts", self.copy("code", "theirs~1")[0])      # the same package files
        self.assertEqual(self.copy("packages", "theirs"), ("", ""))

    def test_only_where_the_main_checkout_has_them(self):
        os.rmdir(f"{self.main}/node_modules")
        self.assertEqual(self.copy("w1"), ("", ""))
        subprocess.run([TOOL, "hook"], cwd=self.main, env=self.env, check=True, timeout=30)
        self.assertFalse(os.path.exists(self.log))


if __name__ == "__main__":
    unittest.main()
