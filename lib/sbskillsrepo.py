"""A person's own skills repo on GitHub (github.com/NAME/skills), on every machine: `box skills repo NAME/skills`.

The repo is cloned once per account into CLONE (outside ~, so the janitor never archives it as a project) and each
skill in it (a folder with a SKILL.md, at the top or under skills/ or */skills/) is linked into the folders the
agents read for every project: ~/.claude/skills (Claude Code, opencode) and ~/.agents/skills (Codex, opencode).
The janitor's tick pulls it about once an hour (fast-forward only: a copy with changes of its own is left alone)
and the links follow: new skills appear, deleted ones go. A skill of the person's own with the same name is never
touched. The choice of repo is copied to the person's other machines by federation (the newest choice wins).

Pure logic plus small helpers that take their paths explicitly, so it's unit-testable. Stdlib only.
"""

import os
import re

CONF_REL = ".config/treehouse/skills-repo.json"     # {"repo": "owner/name", "ts": when it was chosen}
CLONE_REL = ".local/share/treehouse/skills-repo"
STATE_REL = ".sharedbox/skills-repo-state.json"     # last pull: ts, ok, error, skills, conflicts
LINK_DIRS = (".claude/skills", ".agents/skills")
PULL_EVERY = 3600
NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}", re.I)  # a skill folder's name
REPO_RE = re.compile(r"(?:(?:https?://)?(?:www\.)?github\.com[/:])?([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100}?)"
                     r"(?:\.git)?/?")
MAX_SKILLS = 200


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
