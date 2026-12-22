"""Which system this is, and whether it needs a restart. treehouse runs on NixOS (install.sh refuses anything else);
the system's packages come from the machine's NixOS configuration, never from here.

Stdlib only, safe to import unprivileged (nothing runs at import time)."""

import os
import re
import shlex
import time

OS_RELEASE = "/etc/os-release"
NIXOS_BOOTED = "/run/booted-system"
NIXOS_RUNNING = "/run/current-system"
NIXOS_PROFILE = "/nix/var/nix/profiles/system"


def os_release(path=OS_RELEASE):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and re.fullmatch(r"[A-Z_][A-Z0-9_]*", k):
                    try:
                        v = shlex.split(v)[0] if v else ""
                    except (ValueError, IndexError):
                        pass
                    out[k] = v
    except OSError:
        pass
    return out


def family(osr=None):
    """'nixos' or 'other' (where the tests may run)."""
    osr = os_release() if osr is None else osr
    return "nixos" if osr.get("ID", "").lower() == "nixos" else "other"


_FAMILY = None


def current():
    global _FAMILY
    if _FAMILY is None:
        _FAMILY = family()
    return _FAMILY


def nixos_reboot_required(booted=NIXOS_BOOTED, profile=NIXOS_PROFILE):
    """NixOS: a reboot is needed when the system profile (what the next boot runs) has a different
    kernel, initrd, kernel modules or Docker than the running system (a switch never restarts Docker: that would
    stop everyone's containers). Days since the profile changed."""
    def target(base, part):
        try:
            p = os.path.join(base, part)
            return os.path.realpath(p) if os.path.exists(p) else None
        except OSError:
            return None
    if not os.path.exists(booted) or not os.path.exists(profile):
        return None
    if all(target(booted, p) == target(profile, p) for p in ("kernel", "initrd", "kernel-modules", "sw/bin/docker")):
        return None
    try:
        return max(0.0, (time.time() - os.lstat(profile).st_mtime) / 86400)
    except OSError:
        return 0.0


def nixos_start_failed(booted=NIXOS_BOOTED, profile=NIXOS_PROFILE, boot_time=None):
    """The new version's kernel (or initrd) didn't start: this machine has started since the version was installed, and
    came up on another one (boot counting went back). '' or the version's treehouse commit, "?" if it names none."""
    if nixos_reboot_required(booted, profile) is None:
        return ""
    try:
        if boot_time is None:
            with open("/proc/uptime") as f:
                boot_time = time.time() - float(f.read().split()[0])
        if os.lstat(profile).st_mtime >= boot_time:
            return ""
    except (OSError, ValueError, IndexError):
        return ""
    return nixos_commit(profile) or "?"


def running_version(update, system=NIXOS_RUNNING):
    """The treehouse commit this machine runs. update: update.json, which only the updater writes: the system itself says
    it on NixOS, also after a switch by hand; update.json's longer form when that is the same commit."""
    runs, last = nixos_commit(system), str(update.get("commit_full") or update.get("commit") or "")
    return runs if runs and not last.startswith(runs) else last


def nixos_commit(system=NIXOS_PROFILE):
    """The (short) treehouse commit a system was built from, or ''."""
    try:
        with open(os.path.join(system, "etc", "treehouse", "version")) as f:
            return f.read().strip()
    except OSError:
        return ""
