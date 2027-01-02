"""Repairs that merge by themselves, for a maintainer who asked for it (docs/self-heal-merge.md, "The short way").

Off unless the account's repair-signer.json says {"repo": "ada/treehouse", "merge": true}. Every 10 minutes it looks
at that account's own open `self-heal(...)` pull requests, keeps the oldest healthy one up to date with main and
merges it once GitHub calls it clean: every required check passed on exactly that change, on today's main. It uses
the account's own GitHub sign-in, runs nothing from a pull request and never goes around a branch rule."""
import json
import os
import re
import subprocess

CONF_REL = os.path.join(".config", "treehouse", "repair-signer.json")
TITLE = re.compile(r"self-heal\([\w.-]+\): \S")
TRAILER = re.compile(r"(?m)^Self-healed: [0-9a-f]{16}$")
# What decides about merging, and what repair agents are told, stays with a person.
HELD = (".github/", "share/crash-review/")
HELD_FILES = ("AGENTS.md", "CLAUDE.md", "lib/sbhealmerge.py", "docs/self-heal-merge.md")
FIELDS = ("number,title,author,isDraft,isCrossRepository,baseRefName,headRefOid,mergeStateStatus,latestReviews,files,"
          "changedFiles,commits,statusCheckRollup")
MAX_PRS = 30      # GitHub refuses the question for 100: too many commits and authors at once


def repo(home):
    """The repository whose repairs this account lets merge, "" when it didn't ask for that."""
    try:
        with open(os.path.join(home, CONF_REL)) as f:
            d = json.load(f)
        name = d["repo"] if d.get("merge") is True else ""
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    return name if isinstance(name, str) and re.fullmatch(r"[\w.-]{1,40}/[\w.-]{1,100}", name) else ""


def gh(*args):
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=60, check=True,
                          env=dict(os.environ, GH_PROMPT_DISABLED="1")).stdout


def checks(pr):
    """"failed", "running" or "passed" for the newest commit."""
    rows = pr["statusCheckRollup"] or []
    ends = [(r.get("conclusion") or r.get("state") or "").upper() for r in rows]
    if any(e in ("FAILURE", "ERROR", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE") for e in ends):
        return "failed"
    return "passed" if rows and all(e in ("SUCCESS", "SKIPPED", "NEUTRAL") for e in ends) else "running"


def why_not(pr, me):
    """Why a pull request stays for a person, "" when it may merge by itself."""
    paths = [f["path"] for f in pr["files"]]
    if pr["author"]["login"] != me or pr["isCrossRepository"]:
        return "not from this account"
    if not TITLE.match(pr["title"]) or not any(TRAILER.search(c.get("messageBody") or "") for c in pr["commits"]):
        return "not a repair"
    if pr["isDraft"] or pr["baseRefName"] != "main":
        return "not ready"
    if any(r["state"] == "CHANGES_REQUESTED" for r in pr["latestReviews"]):
        return "changes were asked for"
    if not paths or len(paths) != pr["changedFiles"] or any(p.startswith(HELD) or p in HELD_FILES for p in paths):
        return "a person looks at these files"
    if pr["mergeStateStatus"] == "DIRTY":
        return "conflicts with main"
    return "a check failed" if checks(pr) == "failed" else ""


def plan(prs, me):
    """("merge" | "update", pr) for the one next step, or None. One repair at a time: updating them all after every
    merge would run all their checks again for nothing."""
    ready = sorted((p for p in prs if not why_not(p, me)), key=lambda p: p["number"])
    for pr in ready:
        if pr["mergeStateStatus"] == "CLEAN" and checks(pr) == "passed":
            return "merge", pr
    if any(p["mergeStateStatus"] != "BEHIND" for p in ready):
        return None     # one is being checked on today's main
    return ("update", ready[0]) if ready else None


def tick(home, run=gh):
    """One pass: {"ok", "did"}. The head commit goes along, so GitHub refuses when the change moved meanwhile."""
    name = repo(home)
    if not name:
        return {"ok": True, "did": ""}
    try:
        me = run("api", "user", "--jq", ".login").strip()
        prs = json.loads(run("pr", "list", "-R", name, "--state", "open", "--author", me, "--search", "self-heal in:title",
                             "--limit", str(MAX_PRS), "--json", FIELDS))
        step = plan(prs, me)
        if not step:
            return {"ok": True, "did": ""}
        what, pr = step
        n, head = str(int(pr["number"])), pr["headRefOid"]
        if what == "merge":
            run("pr", "merge", n, "-R", name, "--merge", "--match-head-commit", head)
        else:
            run("api", "-X", "PUT", f"repos/{name}/pulls/{n}/update-branch", "-f", f"expected_head_sha={head}")
        return {"ok": True, "did": f"{what} #{n}"}
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as e:
        return {"ok": False, "did": "", "error": str(getattr(e, "stderr", "") or e)[:200]}


if __name__ == "__main__":
    print(json.dumps(tick(os.path.expanduser("~"))))
