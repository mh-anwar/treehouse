"""Merge a single signed repair after the repository's checks for that exact change passed.

Run only from the default branch in the workflow_run job. Never import or run anything from the proposed tree.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import vm_tests  # noqa: E402


def git(*args):
    return subprocess.check_output(["git", *args])


def repair(base, head, scope, signer):
    """Return changed paths only for an intentional repair signed with the configured Ed25519 key."""
    if not re.fullmatch(r"ssh-ed25519 [A-Za-z0-9+/]+={0,2}", signer):
        return []
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (base, head)):
        return []
    # Only a direct child of the checked main commit. No unsigned ancestors or hidden merge parents.
    if git("show", "-s", "--format=%P", head).decode().strip() != base:
        return []
    headers, _, body = git("cat-file", "commit", head).partition(b"\n\n")
    if not re.search(rb"(?m)^gpgsig -----BEGIN SSH SIGNATURE-----$", headers):
        return []
    with tempfile.TemporaryDirectory() as folder:
        allowed = Path(folder, "allowed-signers")
        allowed.write_text(f'treehouse namespaces="git" {signer}\n')
        if subprocess.run(["git", "-c", f"gpg.ssh.allowedSignersFile={allowed}", "-c", "gpg.minTrustLevel=fully",
                           "verify-commit", head], capture_output=True).returncode:
            return []
    message = body.decode()
    if not re.match(r"self-heal\([a-zA-Z0-9_.-]+\): \S", message):
        return []
    trailers = subprocess.check_output(["git", "interpret-trailers", "--parse"], input=body).decode().splitlines()
    if (not any(re.fullmatch(r"Self-healed: [0-9a-f]{16}", t) for t in trailers)
            or [t for t in trailers if t.startswith("Treehouse-Auto-Merge:")] != [f"Treehouse-Auto-Merge: {scope}"]):
        return []
    paths = git("diff", "--no-renames", "--name-only", "-z", base, head).decode().strip("\0").split("\0")
    # Keep CI, the authorization instructions and the merge gate itself under human review.
    if any(not p or p.startswith((".github/", "share/crash-review/")) or p in ("AGENTS.md", "CLAUDE.md")
           or re.search(r"\s", p) for p in paths):
        return []
    return paths


def api(endpoint, **fields):
    args = ["gh", "api", "repos/" + os.environ["GITHUB_REPOSITORY"] + "/" + endpoint]
    if fields:
        args += ["--method", "PUT", "--input", "-"]
    return json.loads(subprocess.check_output(args, input=json.dumps(fields).encode() if fields else None))


def strict_main(request):
    # Effective rules for this branch are visible with metadata read. No admin token in the merge job.
    rules = request("rules/branches/main?per_page=100")
    if not isinstance(rules, list) or len(rules) >= 100:
        return False
    for rule in rules:
        params = rule.get("parameters") or {}
        if rule.get("type") == "required_status_checks" and params.get("strict_required_status_checks_policy") is True:
            required = {c.get("context") for c in params.get("required_status_checks", [])}
            if {"lint", "vm"} <= required:
                return True
    return False


def current_run(request, run, number):
    # Rerunning one run increments its attempt. Reopening a PR can create a second run with a different ID.
    listing = request(f"actions/workflows/checks.yml/runs?event=pull_request&head_sha={run['head_sha']}&per_page=100")
    rows = listing["workflow_runs"]
    if listing["total_count"] != len(rows):
        return False
    found = False
    for row in rows:
        if row["id"] == run["id"]:
            found = (row["run_attempt"] == run["run_attempt"] and row["conclusion"] == "success"
                     and row["status"] == "completed")
        elif not row.get("pull_requests") or any(p["number"] == number for p in row["pull_requests"]):
            if row["run_number"] >= run["run_number"] or row["status"] != "completed":
                return False
    return found


def merge(event, base, signer, request=api):
    run, repo = event["workflow_run"], event["repository"]
    if (run["event"] != "pull_request" or run["conclusion"] != "success" or not signer
            or (run.get("head_repository") or {}).get("id") != repo["id"]
            or repo["default_branch"] != "main" or len(run["pull_requests"]) != 1):
        return False
    ref, head = run["pull_requests"][0], run["head_sha"]
    if (ref["base"]["ref"] != "main" or ref["base"]["sha"] != base or ref["head"]["sha"] != head
            or run["workflow_id"] != request("actions/workflows/checks.yml")["id"]):
        return False
    paths = repair(base, head, f"{repo['full_name']}#{int(ref['number'])}", signer)
    if not paths:
        return False
    path = f"actions/runs/{int(run['id'])}"
    latest = request(path)
    if latest["run_attempt"] != run["run_attempt"] or latest["conclusion"] != "success" or latest["head_sha"] != head:
        return False
    jobs = request(f"{path}/attempts/{int(run['run_attempt'])}/jobs?per_page=100")
    results = {j["name"]: j["conclusion"] for j in jobs["jobs"]}
    needed = vm_tests.needed(paths)
    if jobs["total_count"] != len(results):
        return False
    if needed:       # exactly the tests this change needs, each one passed
        if results != dict.fromkeys(["plan", "lint", "vm", *(f"test ({t})" for t in needed)], "success"):
            return False
    elif (results.pop("plan", ""), results.pop("lint", ""), results.pop("vm", "")) != ("success", "success", "skipped") \
            or set(results.values()) - {"skipped"}:
        return False
    target = f"pulls/{int(ref['number'])}"
    # Honor explicit review holds even on branches where GitHub would allow a merge without approval.
    reviews = request(target + "/reviews?per_page=100")
    if len(reviews) >= 100 or any(r["state"] == "CHANGES_REQUESTED" for r in reviews):
        return False
    pr = request(target)
    if (pr["state"] != "open" or pr["draft"] or pr["mergeable_state"] != "clean" or pr["commits"] != 1
            or pr["base"]["ref"] != "main" or pr["base"]["sha"] != base or pr["head"]["sha"] != head
            or (pr["head"].get("repo") or {}).get("id") != repo["id"]):
        return False
    if not strict_main(request) or not current_run(request, run, ref["number"]):
        return False
    # The API checks the head again under the merge lock. Branch protection enforces an up-to-date base.
    result = request(target + "/merge", sha=head, merge_method="merge")
    return result.get("merged") is True


if __name__ == "__main__":
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    if merge(event, os.environ["GITHUB_SHA"], os.environ.get("SELF_HEAL_SIGNER", "").strip()):
        print("Merged a signed repair.")
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            print("merged=yes", file=out)
    else:
        print("No eligible repair. The pull request stays as it was.")
