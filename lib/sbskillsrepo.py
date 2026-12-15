"""A person's own skills repo on GitHub (github.com/NAME/skills), on every machine: `box skills repo NAME/skills`.

The repo is cloned once per account into CLONE (outside ~, so the janitor never archives it as a project) and each
skill in it (a folder with a SKILL.md, at the top or under skills/ or */skills/) is linked into the folders the
agents read for every project: ~/.claude/skills (Claude Code, opencode) and ~/.agents/skills (Codex, opencode).
A push reaches the machines through a GitHub webhook: on a machine with a public address, choosing the repo also
makes a hook on it (the person's own GitHub sign-in) that posts to HOOK_PATH there with a secret only this account
knows (SECRET_REL). The account's `box` checks GitHub's signature, pulls, and tells the person's other machines to
pull too (federation, over SSH); their laptop holds one SSH connection open (`box skills repo wait`,
share/skills-follow.py) and pulls when it returns. Without a working hook, the tick pulls about once an hour; with
one, once a day as a safety net for a message that never arrived (GitHub doesn't resend). Pulls are fast-forward
only (a copy with changes of its own is left alone) and the links follow: new skills appear, deleted ones go. A
skill of the person's own with the same name is never touched. The choice of repo is copied to the person's other
machines by federation (the newest choice wins). Until a repo is chosen (or turned off), each machine's tick looks
about once a day for the person's own github.com/LOGIN/skills (their GitHub sign-in) and links it if it has skills.

Pure logic plus small helpers that take their paths explicitly, so it's unit-testable. Stdlib only.
"""

import hashlib
import hmac
import json
import os
import re

CONF_REL = ".config/treehouse/skills-repo.json"     # {"repo": "owner/name", "ts": when it was chosen}
CLONE_REL = ".local/share/treehouse/skills-repo"
STATE_REL = ".sharedbox/skills-repo-state.json"     # last pull: ts, ok, error, skills, conflicts
LINK_DIRS = (".claude/skills", ".agents/skills")
SECRET_REL = ".config/treehouse/skills-hook-secret"  # the webhook's secret: this account's alone (0600)
PULL_EVERY = 3600            # no webhook: the tick pulls about this often
PULL_EVERY_HOOKED = 86400    # a webhook brings pushes: the tick's pull is only a safety net
HOOK_FRESH = 8 * 86400       # a peer's nudge counts as "a webhook is working" for this long (they come daily)
WAIT_MAX = 25 * 60           # `box skills repo wait` returns by itself after this long (the laptop asks again)
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.I)  # a skill folder's name
REPO_RE = re.compile(r"(?:(?:https?://)?(?:www\.)?github\.com[/:])?([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)"
                     r"(?:\.git)?/?")
MAX_SKILLS = 200
AUTO_REL = ".sharedbox/skills-repo-auto.json"  # when the tick last looked for the person's own LOGIN/skills
AUTO_EVERY = 86400           # nothing chosen yet: look for it about once a day


def parse_repo(text):
    """"owner/name" from owner/name, github.com/owner/name, https://github.com/owner/name(.git), or a bare owner
    (meaning owner/skills); None when it isn't one."""
    t = (text or "").strip()
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", t):
        return f"{t}/skills"
    if t.startswith("git@"):
        t = t[4:]
    m = REPO_RE.fullmatch(t)
    if not m or m.group(2) in (".", ".."):
        return None
    return f"{m.group(1)}/{m.group(2)}"


def has_skills(paths):
    """Whether a repo's file list (GitHub's tree paths) has a skill where find_skills looks for one."""
    for p in paths:
        parts = p.split("/")
        if parts[-1] != "SKILL.md" or any(x.startswith(".") for x in parts):
            continue
        if len(parts) == 2 or (len(parts) == 3 and parts[0] == "skills") or (len(parts) == 4 and parts[1] == "skills"):
            if NAME_RE.fullmatch(parts[-2]):
                return True
    return False


def find_skills(root):
    """{name: path} of the skills in a clone: folders with a SKILL.md at the top, under skills/, or under
    */skills/ (a plugin layout). The first one found wins a name; dot folders are skipped."""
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


def plan_links(home, clone, skills):
    """What to do in each link folder: [("link", path, target)], [("unlink", path)], conflicts [name].
    Ours = a symlink into the clone. Anything else with a skill's name is the person's own and is left alone."""
    real_clone = os.path.realpath(clone)
    add, drop, conflicts = [], [], []
    for rel in LINK_DIRS:
        d = os.path.join(home, rel)
        for name, target in sorted(skills.items()):
            p = os.path.join(d, name)
            if os.path.islink(p):
                if os.readlink(p) == target:
                    continue
                if is_ours(p, real_clone):
                    drop.append(("unlink", p))
                    add.append(("link", p, target))
                elif name not in conflicts:
                    conflicts.append(name)
            elif os.path.lexists(p):
                if name not in conflicts:
                    conflicts.append(name)
            else:
                add.append(("link", p, target))
        try:
            present = sorted(os.listdir(d))
        except OSError:
            present = []
        for n in present:
            p = os.path.join(d, n)
            if n not in skills and os.path.islink(p) and is_ours(p, real_clone):
                drop.append(("unlink", p))
    return add, drop, conflicts


def is_ours(path, real_clone):
    t = os.readlink(path)
    t = t if os.path.isabs(t) else os.path.join(os.path.dirname(path), t)
    t = os.path.normpath(t)
    return t == real_clone or t.startswith(real_clone + os.sep) or \
        os.path.realpath(t).startswith(real_clone + os.sep)


def apply_links(add, drop):
    for _, p in drop:
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    for _, p, target in add:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        os.symlink(target, p)


def unlink_all(home, clone):
    """Remove every link into the clone (turning the repo off); the person's own skills stay."""
    real = os.path.realpath(clone)
    n = 0
    for rel in LINK_DIRS:
        d = os.path.join(home, rel)
        try:
            names = os.listdir(d)
        except OSError:
            continue
        for name in names:
            p = os.path.join(d, name)
            if os.path.islink(p) and is_ours(p, real):
                os.unlink(p)
                n += 1
    return n


# ---------- the webhook (lib/sharedbox-gate HOOK_PATH -> sharedbox-admin handle_gh_hook -> box _portal) ----------

def hook_url(public_url):
    """Where GitHub posts on this machine, or "" when it has no public address."""
    return public_url.rstrip("/") + "/_hook/github" if public_url and public_url.startswith("https://") else ""


def hook_repo(body):
    """"owner/name" a GitHub push/ping message is about, else None (nothing in it is trusted yet)."""
    try:
        doc = json.loads(body)
        name = doc["repository"]["full_name"]
    except (ValueError, TypeError, KeyError):
        return None
    return name if isinstance(name, str) and parse_repo(name) == name else None


def signature_ok(secret, body, sig):
    """GitHub's X-Hub-Signature-256 ("sha256=<hex>") over the raw body, with the hook's secret."""
    if not secret or not isinstance(sig, str) or not sig.startswith("sha256="):
        return False
    want = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, sig[7:].strip().lower())


def push_matters(event, body):
    """A ping (the hook was just made) or a push to the default branch; pushes to other branches change nothing."""
    if event == "ping":
        return True
    try:
        doc = json.loads(body)
        return doc.get("ref") == "refs/heads/" + str((doc.get("repository") or {}).get("default_branch") or "")
    except (ValueError, AttributeError):
        return False


def pull_every(state, now):
    """How long the tick waits between pulls: a day while a webhook brings pushes here (made, and a message from
    GitHub has come through it, or another machine's nudged us lately), else an hour."""
    hook = state.get("hook") or {}
    hooked = bool(hook.get("ok") and hook.get("seen")) or now - int(state.get("nudged") or 0) < HOOK_FRESH
    return PULL_EVERY_HOOKED if hooked else PULL_EVERY


def hook_body(url, secret):
    """The GitHub API body that makes (or fixes) our hook."""
    return {"name": "web", "active": True, "events": ["push"],
            "config": {"url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"}}


def find_hook(hooks, url):
    """Our hook among the repo's (GET /repos/R/hooks), by its URL; None if there isn't one."""
    for h in hooks if isinstance(hooks, list) else []:
        if isinstance(h, dict) and (h.get("config") or {}).get("url") == url:
            return h
    return None
