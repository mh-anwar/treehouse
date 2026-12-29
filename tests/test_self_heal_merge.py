"""The privileged workflow inspects objects only. All service responses below are local fixtures."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("self_heal_merge", ROOT / ".github" / "self_heal_merge.py")
gate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gate)


@unittest.skipUnless(shutil.which("git") and shutil.which("ssh-keygen"), "Git and OpenSSH")
class Signature(unittest.TestCase):
    def test_only_the_exact_signer_and_scoped_commit_qualify(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                                                             GIT_CONFIG_NOSYSTEM="1", GIT_DIR=d + "/.git", GIT_WORK_TREE=d):
            for key in ("repair", "other"):
                subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", d + "/" + key], check=True)
            signer = " ".join(Path(d, "repair.pub").read_text().split()[:2])
            gate.git("init", "-q", "-b", "main", d)
            gate.git("config", "user.email", "agent@example.net")
            gate.git("config", "user.name", "Agent")
            gate.git("config", "gpg.format", "ssh")
            gate.git("commit", "--allow-empty", "-qm", "base")
            base = gate.git("rev-parse", "HEAD").decode().strip()
            msg = "self-heal(test): repair\n\nSelf-healed: 0123456789abcdef\nTreehouse-Auto-Merge: ada/treehouse#7"
            for key, path, message, allowed in (
                ("repair", "lib/file", msg, True), ("other", "lib/file", msg, False),
                ("", "lib/file", msg, False), ("repair", ".github/actions", msg, False),
                ("repair", "lib/file", msg.replace("#7", "#8"), False),
                ("repair", "lib/file", msg + "\nTreehouse-Auto-Merge: ada/treehouse#8", False),
                ("repair", "lib/file", msg.replace("ada/", "bob/"), False),
                ("repair", "lib/file", msg.replace("self-heal", "fix"), False),
            ):
                with self.subTest(key=key, path=path, message=message):
                    file = Path(d, path)
                    file.parent.mkdir(exist_ok=True)
                    file.write_text("a repair")
                    gate.git("add", "--", str(file))
                    gate.git("-c", f"user.signingkey={d}/{key}", "commit", "-S" if key else "--no-gpg-sign", "-qm", message)
                    head = gate.git("rev-parse", "HEAD").decode().strip()
                    self.assertEqual(gate.repair(base, head, "ada/treehouse#7", signer), [path] if allowed else [])
                    gate.git("reset", "--hard", base)


class Workflow(unittest.TestCase):
    def setUp(self):
        self.head, self.base = "a" * 40, "b" * 40
        self.repo = {"id": 1, "default_branch": "main", "full_name": "ada/treehouse"}
        self.ref = {"number": 7, "head": {"sha": self.head}, "base": {"ref": "main", "sha": self.base}}
        self.run = {"id": 4, "workflow_id": 5, "run_number": 11, "status": "completed", "run_attempt": 1, "event": "pull_request", "conclusion": "success",
                    "head_repository": self.repo, "head_sha": self.head, "pull_requests": [self.ref]}
        self.event = {"workflow_run": self.run, "repository": self.repo}
        self.pr = {"state": "open", "draft": False, "mergeable_state": "clean", "commits": 1,
                   "head": {"repo": self.repo, "sha": self.head}, "base": {"ref": "main", "sha": self.base}}
        self.jobs = self.passed("lib/sharedbox-backup")
        self.data = {"actions/workflows/checks.yml": {"id": 5}, "actions/runs/4": dict(self.run),
                     "actions/runs/4/attempts/1/jobs?per_page=100": self.jobs, "pulls/7": self.pr, "pulls/7/reviews?per_page=100": []}
        self.rules = {"strict_required_status_checks_policy": True, "required_status_checks": [{"context": "lint"}, {"context": "vm"}]}
        self.data["rules/branches/main?per_page=100"] = [{"type": "required_status_checks", "parameters": self.rules}]
        self.runs = {"total_count": 1, "workflow_runs": [dict(self.run)]}
        self.data[f"actions/workflows/checks.yml/runs?event=pull_request&head_sha={self.head}&per_page=100"] = self.runs
        self.writes = []

    @staticmethod
    def passed(*files):
        names = ["lint", "vm", "plan", *(f"test ({t})" for t in gate.vm_tests.needed(files))]
        return {"total_count": len(names), "jobs": [{"name": n, "conclusion": "success"} for n in names]}

    def request(self, path, **fields):
        if fields:
            self.writes.append((path, fields))
            return {"merged": True}
        return self.data[path]

    def check(self, files=("lib/sharedbox-backup",), signer="configured"):
        with patch.object(gate, "repair", return_value=files):
            return gate.merge(self.event, self.base, signer, self.request)

    def test_exact_head_and_vm_selection(self):
        self.assertFalse(self.check(signer=""))
        self.assertFalse(self.check(files=[]))
        self.assertTrue(self.check())
        self.assertEqual(self.writes, [("pulls/7/merge", {"sha": self.head, "merge_method": "merge"})])
        jobs = self.jobs["jobs"]
        self.assertGreater(len(jobs), 3)
        for j in jobs:       # each one counts: not passed, or not there
            for how in ("failure", "skipped", "cancelled", None):
                with self.subTest(job=j["name"], how=how), patch.dict(j, conclusion=how):
                    self.assertFalse(self.check())
            with patch.dict(self.jobs, total_count=len(jobs) - 1, jobs=[x for x in jobs if x is not j]):
                self.assertFalse(self.check(), j["name"])
        self.assertFalse(self.check(files=["lib/sbwarn.py"]), "other tests than this change needs")
        self.assertFalse(self.check(files=["docs/file.md"]))
        nothing = {"plan": "success", "lint": "success", "test": "skipped", "vm": "skipped"}
        self.jobs.update(total_count=4, jobs=[{"name": n, "conclusion": c} for n, c in nothing.items()])
        self.assertTrue(self.check(files=["docs/file.md"]))
        self.assertFalse(self.check())
        self.jobs["jobs"][1]["conclusion"] = "failure"
        self.assertFalse(self.check(files=["docs/file.md"]))

    def test_no_write_for_untrusted_stale_or_incomplete_checks(self):
        for obj, fields in (
            (self.data, {"pulls/7/reviews?per_page=100": [{"state": "CHANGES_REQUESTED"}]}),
            (self.run, {"head_repository": {"id": 3}}), (self.run, {"pull_requests": []}),
            (self.run, {"conclusion": "failure"}), (self.run, {"workflow_id": 8}),
            (self.run, {"event": "push"}), (self.ref["base"], {"sha": "d" * 40}),
            (self.data["actions/runs/4"], {"run_attempt": 2}), (self.jobs, {"total_count": 1}),
            (self.jobs["jobs"][0], {"conclusion": "failure"}), (self.pr["head"], {"sha": "c" * 40}),
            (self.pr["head"], {"repo": {"id": 2}}), (self.pr["base"], {"sha": "c" * 40}),
            (self.pr, {"draft": True}), (self.pr, {"commits": 2}), (self.pr, {"mergeable_state": "blocked"}),
        ):
            with self.subTest(fields=fields), patch.dict(obj, fields):
                self.assertFalse(self.check())
        self.assertFalse(self.writes)

    def test_strict_rules_and_latest_run_across_workflow_ids(self):
        for obj, fields in (
            (self.rules, {"strict_required_status_checks_policy": False}),
            (self.rules, {"required_status_checks": [{"context": "lint"}]}),
            (self.runs, {"total_count": 101}),
            (self.runs["workflow_runs"][0], {"run_attempt": 2}),
            (self.runs["workflow_runs"][0], {"status": "queued"}),
        ):
            with self.subTest(fields=fields), patch.dict(obj, fields):
                self.assertFalse(self.check())
        other = dict(self.run, id=9, run_number=12, conclusion="failure")
        self.runs.update(total_count=2, workflow_runs=[self.run, other])
        self.assertFalse(self.check())
        other.update(status="in_progress", conclusion=None)
        self.assertFalse(self.check())
        self.assertFalse(self.writes)
        other.update(pull_requests=[{"number": 8}])
        self.assertTrue(self.check())
