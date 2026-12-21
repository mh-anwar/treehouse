"""Where treehouse keeps its systemd units, and how it enables them.

Without NixOS (the tests, off a treehouse machine): unit files and drop-ins in /etc/systemd/system, `systemctl enable`.

NixOS: /etc/systemd/system is generated from the system configuration and is read-only, so treehouse
writes its units and drop-ins to /etc/systemd/system.attached instead. That is a unit directory systemd
always reads (it sits just below /etc/systemd/system, above /run and /usr/lib) and NixOS leaves alone.
`systemctl enable` can't work there (it writes symlinks into /etc/systemd/system), so "enabled" means a
drop-in on each of the unit's [Install] targets in the same directory:
    /etc/systemd/system.attached/multi-user.target.d/50-sharedbox-enable-NAME.conf   [Unit] Wants=NAME
Units NixOS itself provides (earlyoom, systemd-oomd, ...) are left to `systemctl`, i.e. to the NixOS
configuration.

Stdlib + sbdistro only. CLI for install.sh:
    python3 -I sbunits.py dir
    python3 -I sbunits.py enable [--now] UNIT...
    python3 -I sbunits.py disable [--now] UNIT...
    python3 -I sbunits.py is-enabled UNIT        (exit 0 = enabled)
"""

import glob
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbdistro  # noqa: E402

ETC = "/etc/systemd/system"
ATTACHED = "/etc/systemd/system.attached"
DROPIN_PREFIX = "50-sharedbox-enable-"


def dropin_mode(fam=None):
    return (fam or sbdistro.current()) == "nixos"


def unit_dir(fam=None):
    """The directory treehouse writes its own unit files and drop-ins to."""
    return ATTACHED if dropin_mode(fam) else ETC


def _template(unit):
    """sharedbox-wifi@wlan0.service -> sharedbox-wifi@.service (the file an instance comes from)."""
    m = re.fullmatch(r"([^@]+@)[^.]*(\.[a-z]+)", unit)
    return m.group(1) + m.group(2) if m else unit


def unit_file(unit, base=None):
    base = base or ATTACHED
    for name in (unit, _template(unit)):
        p = os.path.join(base, name)
        if os.path.isfile(p):
            return p
    return None


def install_targets(path):
    """WantedBy=/RequiredBy= targets from a unit file's [Install] section."""
    targets, section = [], None
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("[") and line.endswith("]"):
                    section = line[1:-1]
                elif section == "Install" and "=" in line:
                    k, v = (x.strip() for x in line.split("=", 1))
                    if k in ("WantedBy", "RequiredBy"):
                        targets += v.split()
    except OSError:
        pass
    return targets


def _dropin_path(target, unit, base=None):
    return os.path.join(base or ATTACHED, f"{target}.d", f"{DROPIN_PREFIX}{unit}.conf")


def _write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def _ours(unit, base=None):
    """A treehouse unit: its file is in system.attached (written at runtime), or it is one of treehouse's own
    units that the NixOS configuration put in /etc/systemd/system (read-only there, so `systemctl enable`
    can't work and a drop-in does the enabling)."""
    if unit_file(unit, base):
        return True
    return unit.startswith(OWN_PREFIXES) and base is None and unit_file(unit, ETC) is not None


OWN_PREFIXES = ("sharedbox-", "heavy.")


def _split(units, fam, base):
    if not dropin_mode(fam):
        return list(units), []
    ours = [u for u in units if _ours(u, base)]
    return [u for u in units if u not in ours], ours


def enable(units, now=False, fam=None, base=None, run=None):
    """Like `systemctl enable [--now] UNITS`; returns 0 on success."""
    run = run or subprocess.run
    classic, ours = _split(units, fam, base)
    rc = 0
    if classic:
        rc |= run(["systemctl", "enable", *(["--now"] if now else []), *classic],
                  capture_output=True).returncode
    if ours:
        for u in ours:
            targets = install_targets(unit_file(u, base) or unit_file(u, ETC)) or ["multi-user.target"]
            for t in targets:
                _write(_dropin_path(t, u, base), f"# treehouse: {u} is enabled\n[Unit]\nWants={u}\n")
        rc |= run(["systemctl", "daemon-reload"], capture_output=True).returncode
        if now:
            rc |= run(["systemctl", "start", *ours], capture_output=True).returncode
    return rc


def disable(units, now=False, fam=None, base=None, run=None):
    """Like `systemctl disable [--now] UNITS`; returns 0 on success."""
    run = run or subprocess.run
    if not dropin_mode(fam):
        return run(["systemctl", "disable", *(["--now"] if now else []), *units],
                   capture_output=True).returncode
    rc, removed = 0, False
    for u in units:
        for p in glob.glob(os.path.join(base or ATTACHED, "*.d", f"{DROPIN_PREFIX}{u}.conf")):
            os.remove(p)
            removed = True
            try:
                os.rmdir(os.path.dirname(p))
            except OSError:
                pass
    classic = [u for u in units if not _ours(u, base)]
    if classic:
        run(["systemctl", "disable", *classic], capture_output=True)
    if removed:
        rc |= run(["systemctl", "daemon-reload"], capture_output=True).returncode
    if now:
        run(["systemctl", "stop", *units], capture_output=True)
    return rc


def is_enabled(unit, fam=None, base=None, run=None):
    run = run or subprocess.run
    if dropin_mode(fam) and _ours(unit, base):
        if glob.glob(os.path.join(base or ATTACHED, "*.d", f"{DROPIN_PREFIX}{unit}.conf")):
            return True
        if unit_file(unit, base):   # written at runtime: only the drop-in enables it
            return False
        # declared by the NixOS configuration: enabled when it is wanted there
    return run(["systemctl", "is-enabled", "--quiet", unit], capture_output=True).returncode == 0


def _cli(argv):
    if not argv:
        sys.exit(__doc__)
    cmd, rest = argv[0], argv[1:]
    now = "--now" in rest
    units = [u for u in rest if u != "--now"]
    if cmd == "dir":
        print(unit_dir())
        return 0
    if cmd == "enable":
        return enable(units, now=now)
    if cmd == "disable":
        return disable(units, now=now)
    if cmd == "is-enabled":
        return 0 if units and is_enabled(units[0]) else 1
    sys.exit(f"unknown command: {cmd}")


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
