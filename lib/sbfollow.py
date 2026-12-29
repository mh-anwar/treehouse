"""Servers that follow the main role (`--follows-main`) and daily standby readiness checks (docs/successor.md).

Any user server (`box serve add NAME --follows-main ...`) or declared role service can opt into following the
main role. When Successor is armed, role-following units are kept out of normal boot (`WantedBy=`) and gated on
`sharedbox-successor may-run NAME`, so a machine that falls back to an older generation or loses its permit never
starts a duplicate copy.

Stdlib only.
"""

import json
import os
import re
import stat

FOLLOW_META_KEY = "follows_main"
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def unit_dropin_text(name):
    """Systemd drop-in snippet that gates a role-following service on the active main lease."""
    return (
        "# Managed by treehouse Successor (--follows-main).\n"
        "[Unit]\n"
        f"Description=treehouse role gate for {name}\n"
        "[Service]\n"
        f"ExecCondition=/usr/local/sbin/sharedbox-successor may-run {name}\n"
    )


def parse_follows_units(unit_dir):
    """Scan a systemd unit directory for `sb-*.service` files marked with `follows_main=1` in X-Treehouse comments."""
    out = {}
    if not os.path.isdir(unit_dir):
        return out
    for fn in sorted(os.listdir(unit_dir)):
        if not fn.startswith("sb-") or not fn.endswith(".service"):
            continue
        path = os.path.join(unit_dir, fn)
        try:
            # A user-controlled FIFO must never block a fence or the readiness check.
            fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY)
            with os.fdopen(fd, "rb", buffering=0) as f:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    continue
                text = f.read(16384).decode("utf-8", errors="replace")
        except OSError:
            continue
        if re.search(r"^\s*#\s*treehouse:follows-main=1\s*$", text, re.M):
            name = fn[3:-8]
            exec_m = re.search(r"^\s*ExecStart=(.+)$", text, re.M)
            wd_m = re.search(r"^\s*WorkingDirectory=(.+)$", text, re.M)
            out[name] = {
                "unit": fn,
                "exec": exec_m.group(1).strip() if exec_m else "",
                "workdir": wd_m.group(1).strip() if wd_m else "",
            }
    return out


def check_local_readiness(services, exists=os.path.exists, is_exec=None):
    """Check whether each declared role-following service could start on THIS machine right now.

    services: {name: {"exec": "...", "workdir": "..."}}.
    Returns {name: {"ok": bool, "missing": [reasons]}}.
    """
    is_exec = is_exec or (lambda p: os.path.isfile(p) and os.access(p, os.X_OK))
    report = {}
    for name, spec in sorted((services or {}).items()):
        missing = []
        wd = str(spec.get("workdir") or "").strip()
        if wd and not exists(wd):
            missing.append(f"folder {wd} is missing")
        ex = str(spec.get("exec") or "").strip()
        if ex:
            prog = ex.split()[0].lstrip("-+@!:")
            if prog.startswith("/") and not is_exec(prog):
                missing.append(f"program {prog} is not installed")
        report[name] = {"ok": not missing, "missing": missing}
    return report


def fleet_readiness_issues(by_machine):
    """Aggregate per-machine readiness checks into plain-English fix lines.

    by_machine: {machine: {service_name: {"ok": bool, "missing": [...]}}}.
    """
    issues = []
    for machine, svcs in sorted((by_machine or {}).items()):
        for name, info in sorted((svcs or {}).items()):
            if isinstance(info, dict) and not info.get("ok"):
                why = "; ".join(info.get("missing") or ["not ready"])
                issues.append(f"{name} would not start on {machine}: {why}")
    return issues


def load_manifest(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}
