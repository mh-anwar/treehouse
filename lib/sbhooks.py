"""treehouse's Claude Code hooks in an account's ~/.claude/settings.json: added once, removed at uninstall.

  python3 -I sbhooks.py remove     (uninstall.sh runs it AS each account) takes treehouse's hooks out again

Always run as the account itself, never as root on someone's home. The settings file is edited in place of its real
path, so a ~/.claude/settings.json that is a symlink (dotfiles repos) stays a symlink. Anything that isn't valid JSON
is left alone, and everything else in the file is kept as it was. Stdlib only.
"""

import json
import os
import sys

GUARD_HOOK = "/usr/lib/sharedbox/sharedbox-cmd-guard"   # lib/sharedbox-cmd-guard: refuses self-defeating commands
BALANCE_HOOK = "/usr/local/bin/box _balance-hook"       # lib/sbbalance.py: new agents go to a machine with room
OURS = (GUARD_HOOK, BALANCE_HOOK, "box _balance-hook")  # what `remove` takes out (PreToolUse)


def settings_path(home):
    return os.path.join(home, ".claude", "settings.json")


def _load(path):
    """The settings dict, {} when there's no file, None when it can't be used (not JSON, not an object)."""
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        return None
    return cfg if isinstance(cfg, dict) else None


def _save(path, cfg):
    """Write through a symlink to its target (atomic there), keeping the file's mode."""
    real = os.path.realpath(path)
    os.makedirs(os.path.dirname(real), exist_ok=True)
    tmp = f"{real}.tmp-{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write("\n")
    try:
        os.chmod(tmp, os.stat(real).st_mode & 0o777)
    except OSError:
        pass
    os.replace(tmp, real)


def _commands(g):
    hs = g.get("hooks") if isinstance(g, dict) else None
    return [str(h.get("command", "")) for h in hs if isinstance(h, dict)] if isinstance(hs, list) else []


def add_pretool_hook(home, mark_name, matcher, command, same=()):
    """A PreToolUse hook, once: merged in without touching anything else. The mark file in ~/.sharedbox means a user
    who removed it keeps it removed. `same`: older spellings of the command that count as already there."""
    mark = os.path.join(home, ".sharedbox", mark_name)
    if os.path.exists(mark):
        return False
    path = settings_path(home)
    cfg = _load(path)
    if cfg is None or not isinstance(cfg.setdefault("hooks", {}), dict):
        return False
    pre = cfg["hooks"].setdefault("PreToolUse", [])
    if not isinstance(pre, list):
        return False
    added = False
    if not any(c.startswith(x) for g in pre for c in _commands(g) for x in (command, *same)):
        pre.append({"matcher": matcher, "hooks": [{"type": "command", "command": command}]})
        _save(path, cfg)
        added = True
    os.makedirs(os.path.dirname(mark), exist_ok=True)
    open(mark, "a").close()
    return added


MARKS = ("guard-hook-added", "balance-hook-added")


def remove_ours(home, ours=OURS, marks=MARKS):
    """Take treehouse's PreToolUse hooks out of the account's settings (a group left empty goes too), and their mark
    files, so a later reinstall adds them again. Returns how many hooks were removed."""
    for m in marks:
        try:
            os.remove(os.path.join(home, ".sharedbox", m))
        except OSError:
            pass
    path = settings_path(home)
    cfg = _load(path)
    pre = ((cfg or {}).get("hooks") or {}).get("PreToolUse") if isinstance((cfg or {}).get("hooks"), dict) else None
    if not isinstance(pre, list):
        return 0
    n, keep = 0, []
    for g in pre:
        hs = g.get("hooks") if isinstance(g, dict) else None
        if not isinstance(hs, list):
            keep.append(g)
            continue
        left = [h for h in hs if not (isinstance(h, dict) and str(h.get("command", "")).startswith(ours))]
        n += len(hs) - len(left)
        if left:
            keep.append({**g, "hooks": left})
    if n:
        cfg["hooks"]["PreToolUse"] = keep
        _save(path, cfg)
    return n


if __name__ == "__main__":
    if sys.argv[1:] == ["remove"]:
        try:
            import pwd  # the account's own home: runuser keeps root's HOME
            remove_ours(pwd.getpwuid(os.getuid()).pw_dir)
        except OSError as e:
            print(f"treehouse hooks: {e}", file=sys.stderr)
    else:
        sys.exit("usage: sbhooks.py remove")
