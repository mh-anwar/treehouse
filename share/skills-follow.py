#!/usr/bin/env python3
"""Keep a laptop's copy of the person's GitHub skills repo current, the moment they push.

A treehouse machine with the repo set up (`box skills repo OWNER/NAME`) gets GitHub's webhook. This script holds one
SSH connection to that machine open (`box skills repo wait`), which returns when the machine's copy moves to a new
commit (or after 25 minutes, to ask again). Then it pulls the laptop's own copy from GitHub (the laptop's own GitHub
sign-in) and links each skill (a folder with a SKILL.md, at the top, under skills/ or */skills/) into
~/.claude/skills and ~/.agents/skills, like the machines do (lib/sbskillsrepo.py). A skill of the person's own with
the same name is never touched. Nothing is polled: while nothing changes, the connection just stays open.

  skills-follow.py --host USER@MACHINE [--dir ~/.local/share/treehouse/skills-repo] [--once]

Installed as a user service by an agent on the laptop: `box skills repo follower` prints this file. Stdlib only.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.I)
REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
LINK_DIRS = (".claude/skills", ".agents/skills")
MAX_SKILLS = 200


def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S ") + msg, flush=True)


def find_skills(root):
    """Same rules as lib/sbskillsrepo.py find_skills."""
    out = {}

    def scan(d):
        try:
            names = sorted(os.listdir(d))
        except OSError:
            return
        for n in names:
            p = os.path.join(d, n)
            if n.startswith(".") or not NAME_RE.fullmatch(n) or os.path.islink(p) or not os.path.isdir(p):
                continue
            if os.path.isfile(os.path.join(p, "SKILL.md")) and n not in out and len(out) < MAX_SKILLS:
                out[n] = p
    scan(root)
    scan(os.path.join(root, "skills"))
    try:
        tops = sorted(os.listdir(root))
    except OSError:
        tops = []
    for t in tops:
        if not t.startswith(".") and t != "skills" and os.path.isdir(os.path.join(root, t, "skills")):
            scan(os.path.join(root, t, "skills"))
    return out


def ours(path, real_clone):
    t = os.readlink(path)
    t = os.path.normpath(t if os.path.isabs(t) else os.path.join(os.path.dirname(path), t))
    return t == real_clone or t.startswith(real_clone + os.sep)


def link(home, clone):
    """Link every skill in the clone; drop our links to skills that are gone. Returns (linked, conflicts)."""
    skills, real = find_skills(clone), os.path.realpath(clone)
    conflicts = set()
    for rel in LINK_DIRS:
        d = os.path.join(home, rel)
        os.makedirs(d, exist_ok=True)
        for name, target in skills.items():
            p = os.path.join(d, name)
            if os.path.islink(p) and ours(p, real):
                if os.readlink(p) != target:
                    os.unlink(p)
                    os.symlink(target, p)
            elif os.path.lexists(p):
                conflicts.add(name)
            else:
                os.symlink(target, p)
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if n not in skills and os.path.islink(p) and ours(p, real):
                os.unlink(p)
    return sorted(skills), sorted(conflicts)


def git(*args, timeout=300):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout, env=env,
                          stdin=subprocess.DEVNULL)


def update(repo, clone):
    """Clone or fast-forward the laptop's copy. Returns an error line, or ""."""
    if not os.path.isdir(os.path.join(clone, ".git")):
        os.makedirs(os.path.dirname(clone), exist_ok=True)
        tries = [["gh", "repo", "clone", repo, clone]] if subprocess.run(
            ["gh", "auth", "status"], capture_output=True).returncode == 0 else []
        tries += [["git", "clone", "-q", f"git@github.com:{repo}.git", clone],
                  ["git", "clone", "-q", f"https://github.com/{repo}.git", clone]]
        err = ""
        for cmd in tries:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=300, stdin=subprocess.DEVNULL,
                               env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
            if not r.returncode:
                return ""
            err = (r.stderr.strip().splitlines() or ["no answer"])[-1]
        return f"couldn't copy {repo} from GitHub: {err}"
    r = git("-C", clone, "pull", "--ff-only", "-q")
    return "" if not r.returncode else "couldn't update it: " + (r.stderr.strip().splitlines() or ["no answer"])[-1]


def wait(host, since, timeout):
    """The machine's answer to `box skills repo wait`, or None when it can't be reached."""
    cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=60",
           "-o", "ServerAliveCountMax=3", host, f"box skills repo wait --since '{since}' --timeout {timeout}"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout + 120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return None
    for line in reversed(r.stdout.splitlines()):
        try:
            out = json.loads(line)
        except ValueError:
            continue
        if isinstance(out, dict):
            return out
    log(f"no answer from {host}: " + ((r.stderr.strip().splitlines() or ["?"])[-1]))
    return None


def rules(host, home):
    """The crash-review rules treehouse ships, into ~/.local/share/treehouse/crash-review (a laptop's crash
    watcher reads them there). Best effort: an older machine without `box crash rules` just answers nothing."""
    r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=20", host, "box crash rules"],
                       capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    try:
        files = json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except ValueError:
        return
    dst = os.path.join(home, ".local", "share", "treehouse", "crash-review")
    for name in ("RULES.md", "dedupe_key.py"):
        text = files.get(name) if isinstance(files, dict) else None
        if not isinstance(text, str) or not text:
            continue
        p = os.path.join(dst, name)
        try:
            with open(p) as f:
                if f.read() == text:
                    continue
        except OSError:
            pass
        os.makedirs(dst, exist_ok=True)
        with open(p + ".tmp", "w") as f:
            f.write(text)
        os.replace(p + ".tmp", p)
        log(f"crash-review rules: updated {name}")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--host", required=True, help="USER@MACHINE: a treehouse machine with your skills repo set up")
    ap.add_argument("--dir", default="~/.local/share/treehouse/skills-repo")
    ap.add_argument("--timeout", type=int, default=25 * 60)
    ap.add_argument("--once", action="store_true", help="pull once now and stop")
    a = ap.parse_args()
    home, clone = os.path.expanduser("~"), os.path.expanduser(a.dir)
    seen, backoff = "", 30
    while True:
        out = wait(a.host, seen, 1 if a.once else a.timeout)
        if out is None or not out.get("ok"):
            if a.once:
                sys.exit(1)
            time.sleep(backoff)  # offline, asleep, the machine restarting: try again, slower each time
            backoff = min(backoff * 2, 600)
            continue
        backoff = 30
        try:  # the machine answered: it may ship newer crash-review rules (they come with treehouse updates)
            rules(a.host, home)
        except (OSError, subprocess.SubprocessError):
            pass
        repo = str(out.get("repo") or "")
        if not REPO_RE.fullmatch(repo):
            log("no skills repo is set up on the machine (box skills repo OWNER/NAME)")
            if a.once:
                sys.exit(1)
            time.sleep(600)
            continue
        if out.get("commit") != seen or a.once:
            err = update(repo, clone)
            linked, conflicts = link(home, clone) if os.path.isdir(clone) else ([], [])
            log(f"{repo}: " + (err or f"{len(linked)} skills ({', '.join(linked)})")
                + (f"; left alone because you have your own: {', '.join(conflicts)}" if conflicts else ""))
            if not err:
                seen = str(out.get("commit") or "")
            elif not a.once:  # the next answer comes right away: try again after a pause, slower each time
                time.sleep(backoff)
                backoff = min(backoff * 2, 600)
        if a.once:
            return


if __name__ == "__main__":
    main()
