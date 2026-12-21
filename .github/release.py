#!/usr/bin/env python3
"""Nightly test releases of treehouse, and draft notes for the stable ones made by hand.

  release.py nightly [--dry-run]   (.github/workflows/nightly.yml) make vX.Y.Z-nightly.YYYYMMDD.N, a GitHub
                                   pre-release of main, when main moved since the newest release (stable or
                                   nightly) and main's checks passed. X.Y.Z is the next minor after the newest
                                   stable release.
  release.py notes [TARGET]        print a draft of notes for a stable release of TARGET (default origin/main):
                                   every pull request since the newest stable release. A person rewrites it for
                                   people (CONTRIBUTING.md, "Releases") before `gh release create`.

Machines install only stable releases unless UPDATE_FOLLOW=nightly. Stdlib only; uses git and gh.

Release lines (RELEASE_LINE at the repo root): main is the NixOS line, tagged nixos-vX.Y.Z (and
nixos-vX.Y.Z-nightly...). The Debian/Ubuntu line lives on release/2.4 with plain vX.Y.Z tags. Updaters before the
NixOS line only look at plain vX.Y.Z tags, so a Debian/Ubuntu machine never even sees a NixOS-only release and
stays on its line; the NixOS updater only looks at nixos- tags.
"""
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def release_line(root=HERE):
    try:
        with open(os.path.join(root, "RELEASE_LINE")) as f:
            return f.read().strip()
    except OSError:
        return ""


def use_line(prefix):
    """Tags of the release line with PREFIX ("" = Debian/Ubuntu's vX.Y.Z, "nixos-" = the NixOS line)."""
    global PREFIX, STABLE_RE, NIGHTLY_RE
    PREFIX = prefix
    STABLE_RE = re.compile(r"^" + re.escape(PREFIX) + r"v(\d+)\.(\d+)\.(\d+)$")
    NIGHTLY_RE = re.compile(r"^" + re.escape(PREFIX) + r"v(\d+)\.(\d+)\.(\d+)-nightly\.(\d{8})\.(\d+)$")


use_line("nixos-" if release_line() == "nixos" else "")
PLAIN_STABLE_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
PR_RE = re.compile(r"\(#(\d+)\)\s*$|^Merge pull request #(\d+)\b")
CHECKS_WORKFLOW = "lint.yml"


def version_key(tag):
    """Sort key: a stable X.Y.Z comes after every X.Y.Z-nightly; None for any other tag."""
    m = STABLE_RE.match(tag)
    if m:
        return tuple(map(int, m.groups())) + (1, 0, 0)
    m = NIGHTLY_RE.match(tag)
    if m:
        a, b, c, day, n = map(int, m.groups())
        return (a, b, c, 0, day, n)
    return None


def newest(tags, stable_only=False):
    pick = [t for t in tags if version_key(t) and (not stable_only or STABLE_RE.match(t))]
    return max(pick, key=version_key) if pick else ""


def nightly_tag(stable, day, run, line_start=""):
    """The nightly after STABLE ([nixos-]vX.Y.Z): the next minor version, dated DAY (YYYYMMDD), run number RUN.
    A line with no stable release yet starts at the next major after LINE_START (the newest plain vX.Y.Z)."""
    if stable:
        a, b, _ = map(int, STABLE_RE.match(stable).groups())
        return f"{PREFIX}v{a}.{b + 1}.0-nightly.{day}.{run}"
    if PREFIX and line_start:
        a = int(PLAIN_STABLE_RE.match(line_start).group(1))
        return f"{PREFIX}v{a + 1}.0.0-nightly.{day}.{run}"
    return f"{PREFIX}v0.1.0-nightly.{day}.{run}"


def pr_numbers(subjects):
    """Pull request numbers in SUBJECTS (squash "... (#N)" or "Merge pull request #N ..."), oldest first, once."""
    seen = []
    for s in subjects:
        m = PR_RE.search(s)
        n = int(m.group(1) or m.group(2)) if m else None
        if n and n not in seen:
            seen.append(n)
    return seen


def clean_title(title):
    return re.sub(r"\s*\(#\d+\)\s*$", "", title).strip()


def release_note(body):
    """The text under a "Release note(s)" heading in a pull request body, or ''."""
    m = re.search(r"^#{1,4}\s*Release notes?\s*$(.*?)(?=^#{1,4}\s|\Z)", body or "", re.M | re.S | re.I)
    return m.group(1).strip() if m else ""


def render(items):
    """Markdown list, one line (or the PR's own release note) per item: dicts with number, title, body."""
    out = []
    for it in items:
        ref = f" (#{it['number']})" if it.get("number") else ""
        note = release_note(it.get("body", ""))
        if note:
            first, *rest = note.splitlines()
            out.append(f"- {first.lstrip('- ').strip()}{ref}")
            out.extend("  " + line if line.strip() else "" for line in rest)
        else:
            out.append(f"- {clean_title(it['title'])}{ref}")
    return "\n".join(out)


def sh(*args, check=True):
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{' '.join(args[:3])} failed: {r.stderr.strip()[-400:]}")
    return r.stdout.strip()


def tags():
    return sh("git", "tag", "--list", f"{PREFIX}v*").splitlines()


def plain_stable():
    plain = [t for t in sh("git", "tag", "--list", "v*").splitlines() if PLAIN_STABLE_RE.match(t)]
    return max(plain, key=lambda t: tuple(map(int, PLAIN_STABLE_RE.match(t).groups()))) if plain else ""


def changes(since, target):
    """[{number, title, body}] for every change on TARGET's first-parent line after SINCE."""
    rng = f"{since}..{target}" if since else target
    subjects = sh("git", "log", "--first-parent", "--reverse", "--format=%s", rng).splitlines()
    items, done = [], set()
    for s in subjects:
        nums = pr_numbers([s])
        if not nums:
            items.append({"number": None, "title": s, "body": ""})
            continue
        if nums[0] in done:
            continue
        done.add(nums[0])
        raw = sh("gh", "pr", "view", str(nums[0]), "--json", "number,title,body", check=False)
        items.append(json.loads(raw) if raw else {"number": nums[0], "title": s, "body": ""})
    return items


def checks_passed(sha):
    """'yes', 'no' or 'pending' for main's checks on SHA."""
    raw = sh("gh", "run", "list", "--workflow", CHECKS_WORKFLOW, "--commit", sha, "--json", "status,conclusion",
             check=False)
    runs = json.loads(raw or "[]")
    if any(r.get("conclusion") == "success" for r in runs):
        return "yes"
    if not runs or any(r.get("status") != "completed" for r in runs):
        return "pending"
    return "no"


def nightly(dry_run):
    target = sh("git", "rev-parse", "origin/main^{commit}")
    all_tags = tags()
    last = newest(all_tags)
    if last and sh("git", "rev-parse", f"{last}^{{commit}}") == target:
        print(f"nothing new on main since {last}")
        return 0
    passed = checks_passed(target)
    if passed != "yes":
        print(f"main ({target[:12]}) checks: {passed}; no nightly tonight")
        return 1 if passed == "no" else 0
    tag = nightly_tag(newest(all_tags, stable_only=True), time.strftime("%Y%m%d", time.gmtime()),
                      os.environ.get("GITHUB_RUN_NUMBER", "0"), plain_stable())
    body = (f"Nightly test release of main. Only machines set to follow nightly releases install it.\n\n"
            f"## Since {last or 'the start'}\n\n{render(changes(last, target))}\n")
    print(tag)
    print(body)
    if dry_run:
        return 0
    notes = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "nightly-notes.md")
    with open(notes, "w") as f:
        f.write(body)
    sh("gh", "release", "create", tag, "--target", target, "--prerelease", "--latest=false",
       "--title", f"treehouse {tag[len(PREFIX) + 1:]}" + (" for NixOS" if PREFIX else ""), "--notes-file", notes)
    return 0


def notes(target):
    since = newest(tags(), stable_only=True)
    print(f"<!-- draft: changes from {since or 'the start'} to {target}; rewrite for people before release -->")
    print(render(changes(since, target)))
    return 0


def main(argv):
    if argv[:1] == ["nightly"]:
        return nightly("--dry-run" in argv)
    if argv[:1] == ["notes"]:
        return notes(argv[1] if len(argv) > 1 else "origin/main")
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
