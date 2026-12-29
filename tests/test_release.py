"""Nightly releases and stable-release draft notes (.github/release.py): versions, PR numbers, notes. No network."""

import base64
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("sbrelease_t", os.path.join(ROOT, ".github", "release.py"))
rel = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rel)


class Versions(unittest.TestCase):
    """The Debian/Ubuntu line's plain vX.Y.Z tags (release/2.4)."""
    def setUp(self):
        rel.use_line("")

    def tearDown(self):
        rel.use_line("nixos-" if rel.release_line() == "nixos" else "")

    def test_newest(self):
        tags = ["v2.1.0", "v2.2.0", "v2.3.0-nightly.20261214.3", "v2.10.0-rc1", "install-counter", "v2.3.0"]
        self.assertEqual(rel.newest(tags), "v2.3.0")
        self.assertEqual(rel.newest(tags[:3]), "v2.3.0-nightly.20261214.3")
        self.assertEqual(rel.newest(tags[:3], stable_only=True), "v2.2.0")
        self.assertEqual(rel.newest(["v1.9.0", "v1.10.0"]), "v1.10.0")
        self.assertEqual(rel.newest(["v1.1.0-nightly.20260102.1", "v1.1.0-nightly.20260101.9"]),
                         "v1.1.0-nightly.20260102.1")

    def test_nightly_tag_is_next_minor(self):
        self.assertEqual(rel.nightly_tag("v2.2.0", "20261214", "7"), "v2.3.0-nightly.20261214.7")
        self.assertEqual(rel.nightly_tag("v2.2.1", "20261214", "7"), "v2.3.0-nightly.20261214.7")
        self.assertTrue(rel.NIGHTLY_RE.match(rel.nightly_tag("", "20261214", "1")))


class Notes(unittest.TestCase):
    def test_pr_numbers(self):
        subjects = ["tools: x (#82)", "Merge pull request #71 from someone/branch", "direct push", "again (#82)"]
        self.assertEqual(rel.pr_numbers(subjects), [82, 71])

    def test_release_note_section_wins(self):
        body = "Why.\n\n## Release note\nBackups every hour.\nOff until you pick a drive.\n\n## Tests\nran"
        out = rel.render([{"number": 74, "title": "backup: restic (#74)", "body": body},
                          {"number": 75, "title": "net: fix (#75)", "body": "no section"},
                          {"number": None, "title": "direct push", "body": ""}])
        self.assertEqual(out.splitlines(), ["- Backups every hour. (#74)", "  Off until you pick a drive.",
                                            "- net: fix (#75)", "- direct push"])




class Ready(unittest.TestCase):
    def test_a_stable_release_brings_its_own_text(self):
        def sh(*a, check=True):
            return "- Something new" if a[:2] == ("git", "show") and a[2].endswith("whatsnew/3.1.0.md") else ""
        with mock.patch.object(rel, "sh", sh), mock.patch.object(rel, "older_packages", lambda t: ""), \
                mock.patch.object(rel, "tags", lambda: ["nixos-v3.0.0", "nixos-v3.2.0-nightly.20261224.1"]), mock.patch("builtins.print"):
            self.assertEqual([rel.ready(v, "abc") for v in ("3.1.0", "3.2.0", "3.0.0", "v3.1.0")], [0, 1, 1, 1])


class NixOSLine(unittest.TestCase):
    """main's NixOS line: nixos-vX.Y.Z tags, which updaters of the 2.4 line never match."""
    def setUp(self):
        rel.use_line("nixos-")

    def tearDown(self):
        rel.use_line("nixos-" if rel.release_line() == "nixos" else "")

    def test_main_is_the_nixos_line(self):
        self.assertEqual(rel.release_line(), "nixos")

    def test_plain_tags_are_another_line(self):
        tags = ["v2.4.1", "v2.4.0", "nixos-v3.0.0-nightly.20261222.5"]
        self.assertEqual(rel.newest(tags), "nixos-v3.0.0-nightly.20261222.5")
        self.assertEqual(rel.newest(tags, stable_only=True), "")

    def test_first_nightly_is_the_next_major(self):
        self.assertEqual(rel.nightly_tag("", "20261222", "7", "v2.4.1"), "nixos-v3.0.0-nightly.20261222.7")
        self.assertEqual(rel.nightly_tag("nixos-v3.0.0", "20261230", "9", "v2.4.1"), "nixos-v3.1.0-nightly.20261230.9")

    def test_old_updaters_never_see_them(self):
        old_stable = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")              # 2.4's sharedbox-update RELEASE_RE
        old_nightly = re.compile(r"^v(\d+)\.(\d+)\.(\d+)-nightly\.(\d{8})\.(\d+)$")
        for t in ("nixos-v3.0.0", "nixos-v3.1.0-nightly.20261230.9"):
            self.assertIsNone(old_stable.match(t))
            self.assertIsNone(old_nightly.match(t))


class Image(unittest.TestCase):
    """The USB installer image: what is attached to a release is exactly the file that was tested."""
    def files(self, d, size=2500, part=1000):
        iso, out = os.path.join(d, "x.iso"), os.path.join(d, "out")
        with open(iso, "wb") as f:
            f.write(os.urandom(size))
        with mock.patch.object(rel, "PART_MAX", part), mock.patch.object(rel, "output") as said:
            rel.image_files(iso, out, "a" * 40)
        return out, said.call_args[1]["sha256"]

    def test_a_file_github_takes_or_parts_and_the_description_last(self):
        self.assertLess(rel.PART_MAX, 2 << 30)
        with tempfile.TemporaryDirectory() as d:
            out, sha = self.files(d, size=900)
            self.assertEqual([os.path.basename(x) for x in rel.image_check(out, sha)],
                             ["treehouse-installer.iso", "treehouse-installer.iso.sha256", "treehouse-stick.py", "treehouse-installer.json"])
        with tempfile.TemporaryDirectory() as d:
            out, sha = self.files(d)
            self.assertEqual(len(rel.image_check(out, sha)), 6)
            for spoil in (lambda: rel.image_check(out, "b" * 64), lambda: open(os.path.join(out, "treehouse-installer.iso.part2"), "ab").write(b"x")
                          and rel.image_check(out, sha)):
                with self.assertRaises(SystemExit):
                    spoil()

    def test_the_stick_maker_understands_the_description(self):
        from test_stick import ts
        with tempfile.TemporaryDirectory() as d:
            out, sha = self.files(d)
            with open(os.path.join(out, rel.IMAGE_INFO)) as f:
                info = ts.check_manifest(json.load(f))
            self.assertEqual((info["sha256"], ts.MANIFEST), (sha, rel.IMAGE_INFO))
            self.assertIn("Europe/Berlin", info["zones"])

    def test_a_stable_release_gets_the_nightly_of_the_same_commit(self):
        rel.use_line("nixos-")
        def r(tag, image=True):
            return {"tag_name": tag, "assets": [{"name": rel.IMAGE_INFO}] if image else []}
        commits = {"nixos-v3.1.0": "a", "nixos-v3.1.0-nightly.20270101.1": "a", "nixos-v3.1.0-nightly.20270102.2": "a", "nixos-v3.1.0-nightly.20270103.3": "b"}
        rs = [r(t) for t in commits if "nightly" in t]
        self.assertEqual(rel.same_commit_nightly("nixos-v3.1.0", rs, commits.get), "nixos-v3.1.0-nightly.20270102.2")
        self.assertEqual(rel.same_commit_nightly("nixos-v3.1.0", [r("nixos-v3.1.0-nightly.20270101.1", False), rs[2]], commits.get), "")

    def test_every_release_waits_for_the_installation_test(self):
        for name, job in (("nightly.yml", "needs: [ plan, test, image ]"), ("security.yml", "needs: [plan, push, test, image]")):
            with open(os.path.join(ROOT, ".github", "workflows", name)) as f:
                text = f.read()
            self.assertIn(job, text)
            self.assertIn("IMAGE_SHA256: ${{ needs.image.outputs.sha256 }}", text)


class Security(unittest.TestCase):
    """The nightly check for security fixes: the last stable release with newer packages."""
    def setUp(self):
        rel.use_line("nixos-")
        self.addCleanup(rel.use_line, "nixos-" if rel.release_line() == "nixos" else "")

    def test_the_next_patch_of_the_newest_stable(self):
        self.assertEqual(rel.security_tag("nixos-v3.1.9"), "nixos-v3.1.10")

    def test_weekly_or_at_once(self):
        day, old = 86400, ("a", 100 * 86400)
        none, ssh = (lambda *a: []), (lambda *a: ["OpenSSH"])
        self.assertEqual(rel.security_why(old, ("a", 200 * day), ssh), "")          # same packages
        self.assertEqual(rel.security_why(old, ("b", 99 * day), ssh), "")           # never back
        self.assertEqual(rel.security_why(old, ("b", 103 * day), none), "")
        self.assertIn("OpenSSH", rel.security_why(old, ("b", 101 * day), ssh))
        self.assertTrue(rel.security_why(old, ("b", 107 * day), none))

    def test_no_stable_release_yet(self):
        with mock.patch.object(rel, "tags", lambda: ["nixos-v3.0.0-nightly.20261222.1"]), \
                mock.patch.object(rel, "sh", side_effect=AssertionError):
            self.assertEqual(rel.security_plan(), 0)

    def test_a_real_repository(self):
        """The commit has only a new nixpkgs (and main's workflows, or GitHub refuses the release); publish takes that
        commit and nothing else."""
        with tempfile.TemporaryDirectory() as d:
            up, repo = os.path.join(d, "up.git"), os.path.join(d, "repo")
            real = subprocess.run
            git = lambda *a: real(["git", "-c", "tag.gpgsign=false", "-c", "commit.gpgsign=false", *a], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
            lock = lambda rev, days: json.dumps({"nodes": {"nixpkgs": {"original": {"ref": "nixos-26.11"}, "locked": {  # noqa: E731
                "owner": "NixOS", "repo": "nixpkgs", "type": "github", "rev": rev, "lastModified": days * 86400}}}})

            def workflow(text):
                os.makedirs(os.path.join(repo, rel.WORKFLOWS), exist_ok=True)
                with open(os.path.join(repo, rel.WORKFLOWS, "x.yml"), "w") as f:
                    f.write(text)
                git("add", "-A")
                git("commit", "-qm", "workflow")
                git("push", "-q", "origin", "main")
                git("fetch", "-q", "origin")
            real(["git", "init", "-q", "--bare", up], check=True)
            real(["git", "init", "-q", "-b", "main", repo], check=True)
            git("config", "user.name", "t")
            git("config", "user.email", "t@example.net")
            git("remote", "add", "origin", up)
            with open(os.path.join(repo, "flake.lock"), "w") as f:
                f.write(lock("a", 100))
            workflow("old")
            git("tag", "nixos-v3.0.0")
            workflow("new")
            made, out, channel = [], os.path.join(d, "out"), ["diverged"]

            def run(cmd, **kw):
                if cmd[:2] == ("gh", "api"):
                    self.assertIn("repos/NixOS/nixpkgs/compare/b...nixos-26.11", cmd)
                    return subprocess.CompletedProcess(cmd, 0, channel[0], "")
                if cmd[0] == "gh":
                    made.append(cmd)
                elif cmd[0] == "nix" and "update" in cmd:
                    with open(os.path.join(cmd[-1], "flake.lock"), "w") as f:
                        f.write(lock("b", 108))
                elif cmd[0] == "nix":
                    return subprocess.CompletedProcess(cmd, 0, '["vm-basics"]' if "--apply" in cmd else "{}", "")
                else:
                    return real(cmd, cwd=repo, **kw)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            with mock.patch.object(rel.subprocess, "run", run), mock.patch.dict(os.environ, GITHUB_OUTPUT=out):
                rel.security_plan()
                read = lambda: dict(line.rstrip("\n").split("=", 1) for line in open(out))  # noqa: E731
                plan = read()
                lock_text = base64.b64decode(plan["lock"]).decode()
                with self.assertRaises(SystemExit):         # not NixOS's own nixpkgs
                    rel.security_commit(plan["tag"], lock_text.replace("NixOS", "someone"), "x")
                with self.assertRaises(SystemExit):         # a commit that isn't on the channel branch
                    rel.security_commit(plan["tag"], lock_text, plan["why"])
                channel[0] = "ahead"
                rel.security_commit(plan["tag"], lock_text, plan["why"])
                got = read()
                self.assertEqual(git("show", got["sha"] + ":" + rel.WORKFLOWS + "/x.yml"), "new")
                self.assertEqual((got["tag"], got["tests"]), ("nixos-v3.0.1", '["vm-basics"]'))
                rel.security_publish(got["tag"], got["sha"])
                self.assertEqual(made[0][:4], ("gh", "release", "create", "nixos-v3.0.1"))
                self.assertEqual(made[0][made[0].index("--target") + 1], got["sha"])
                workflow("newer")                           # main moved on while the tests ran
                with self.assertRaises(SystemExit):
                    rel.security_publish(got["tag"], got["sha"])
                with open(os.path.join(repo, "other"), "w") as f:
                    f.write("x")
                git("add", "-A")
                git("commit", "-qm", "more than packages")
                with self.assertRaises(SystemExit):
                    rel.security_publish("nixos-v3.0.1", git("rev-parse", "HEAD"))
                # a stable release from main must not go back to older packages
                git("tag", "nixos-v3.0.1", got["sha"])
                self.assertIn("older packages", rel.older_packages("main"))


class Withdraw(unittest.TestCase):
    """In a real repository: the second tag, what machines will do, and what a security release is then built on."""
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.repo, up, real, self.gh = os.path.join(d.name, "repo"), os.path.join(d.name, "up.git"), subprocess.run, []
        real(["git", "init", "-q", "--bare", up], check=True)
        real(["git", "init", "-q", "-b", "main", self.repo], check=True)
        self.git = lambda *a: real(["git", *a], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()
        for k, v in (("user.name", "t"), ("user.email", "t@example.net"), ("tag.gpgsign", "false"), ("commit.gpgsign", "false")):
            self.git("config", k, v)
        self.git("remote", "add", "origin", up)
        os.makedirs(os.path.join(self.repo, "share"))

        def run(cmd, **kw):
            if cmd[0] == "gh":
                self.gh.append(cmd)
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return real(cmd, cwd=self.repo, **kw)
        what = mock.patch.object(rel.subprocess, "run", run)
        what.start()
        self.addCleanup(what.stop)
        for v, floor in (("3.1.0", "3.1.0"), ("3.1.1", "3.1.0"), ("3.2.0", "3.2.0")):
            self.release(v, floor)

    def release(self, v, floor):
        with open(os.path.join(self.repo, "share", "update-floor"), "w") as f:
            f.write(floor + "\n")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", v)
        self.git("tag", f"nixos-v{v}")

    def withdraw(self, *a):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rel.main(["withdraw", *a])
        return out.getvalue()

    def test_one_with_a_way_back(self):
        self.git("tag", "-d", "nixos-v3.2.0")
        why = "Mail that came in at night was lost."
        self.assertIn("go back to nixos-v3.1.0", self.withdraw("nixos-v3.1.1", why))
        self.assertEqual((self.git("tag", "--list", "*withdrawn"), self.gh), ("", []))      # only said, nothing made
        self.withdraw("nixos-v3.1.1", why, "--publish")
        self.assertEqual(self.git("rev-parse", "nixos-v3.1.1-withdrawn^{commit}"), self.git("rev-parse", "nixos-v3.1.1^{commit}"))
        self.assertIn("nixos-v3.1.1-withdrawn", self.git("ls-remote", "--tags", "origin"))
        self.assertIn(why, self.git("cat-file", "tag", "nixos-v3.1.1-withdrawn"))
        self.assertEqual([c[3] for c in self.gh], ["nixos-v3.1.1", "nixos-v3.1.0"])
        self.assertEqual(rel.security_from(), ("nixos-v3.1.0", "nixos-v3.1.2"))             # never a number twice
        with self.assertRaises(SystemExit):
            self.withdraw("nixos-v3.1.1", why, "--publish")

    def test_one_that_allows_no_older_version(self):
        self.assertIn("allows no older version", self.withdraw("nixos-v3.2.0", "It loses mail sometimes.", "--publish"))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(rel.security_from(), ("", ""))      # 3.2.1 made from 3.1.1 would take them below it
        self.release("3.2.1", "3.2.0")
        self.assertEqual(rel.security_from(), ("nixos-v3.2.1", "nixos-v3.2.2"))

    def test_what_it_refuses(self):
        self.git("tag", "nixos-v3.1.0-withdrawn", "nixos-v3.2.0")
        for tag, why in (("nixos-v9.9.9", "It loses mail sometimes."), ("v3.1.1", "It loses mail sometimes."),
                         ("nixos-v3.1.1", "bad"), ("nixos-v3.1.0", "It loses mail sometimes.")):
            with self.assertRaises(SystemExit, msg=tag):
                self.withdraw(tag, why, "--publish")
        self.assertEqual(self.gh, [])


if __name__ == "__main__":
    unittest.main()
