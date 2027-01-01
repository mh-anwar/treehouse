"""This account, its limits and settings, and the helpers every other sbbox module uses."""

import json
import os
import pwd
import re
import socket
import subprocess
import sys
import time

import sbcommon as sb

BOX = os.path.join(os.path.dirname(os.path.realpath(__file__)), "box")  # the command, to run itself

CFG = sb.load_config()
BRAND = sb.brand(CFG)
ME = pwd.getpwuid(os.getuid())
HOME = os.environ.get("HOME") or ME.pw_dir
STATUS_FILE = os.path.join(HOME, ".sharedbox", "status.json")


def is_friend():
    return sb.cfg_int(CFG, "FRIEND_UID_MIN") <= ME.pw_uid <= sb.cfg_int(CFG, "FRIEND_UID_MAX")


OWNER_LIMITS = os.path.join(HOME, ".sharedbox", "limits.json")


def my_limits():
    rec = sb.registry().get("users", {}).get(ME.pw_name)
    lim = sb.user_limits(CFG, rec)
    if not rec and ME.pw_name in sb.admin_users(CFG):
        # the janitor never enforces a disk budget on the owner accounts: theirs is only what their agents are
        # told to stay within, so they set it themselves (`box limits disk N`)
        own = sb.read_json(OWNER_LIMITS, {}) or {}
        if str(own.get("DISK_BUDGET_GB", "")).isdigit():
            lim["DISK_BUDGET_GB"] = own["DISK_BUDGET_GB"]
    return lim


def ports():
    return sb.port_range(CFG, ME.pw_uid) if is_friend() else None


def fmt_ts(ts):
    # with the zone: agents otherwise guess UTC (the box's own clock is local time)
    return time.strftime("%a %b %d %H:%M %Z", time.localtime(ts))


def size_text(v):
    """'28160M' -> '27.5 GB' (limits as people read them); '' for nothing."""
    try:
        n = sb.parse_size(v) if v not in (None, "") else None
    except ValueError:
        return str(v)
    return sb.size_text(n) if n else ""


def reboot_days():
    return sb.reboot_days(CFG)


def archive_until_text():
    return f"restorable for {CFG['ARCHIVE_DAYS']} days with `box restore NAME`"


REBOOT_BACK = ("Comes back by itself: `box serve` services, group servers (`box shared`), T3. "
               "Everything else stops (tmux, nohup, running builds): save work and finish long jobs before then.")


def backup_note():
    """The agent rules' line on backups: where this machine's backup goes, if anywhere."""
    repo = str(CFG.get("BACKUP_DIR") or "").strip()
    if not repo:
        return "nothing is backed up"
    if repo.startswith("/"):
        return "the regular backup to this machine's second drive is no substitute"
    return "the regular backup to another machine is no substitute"


UNIT_DIR = os.path.join(HOME, ".config", "systemd", "user")


def sctl(*args, capture=False):
    env = dict(os.environ, XDG_RUNTIME_DIR=f"/run/user/{ME.pw_uid}")
    return subprocess.run(["systemctl", "--user", *args], env=env, text=True,
                          capture_output=capture)


def unit(name):
    if not name.replace("-", "").replace("_", "").isalnum() or len(name) > 40:
        sys.exit("service name: letters, digits, - and _ only")
    if name in ("t3", "t3-proxy"):
        sys.exit(f"service name: {name} is taken by T3; pick another")
    return f"sb-{name}.service"


def sd_escape(s):
    return s.replace("%", "%%").replace("$", "$$")


def machine_name():
    """This machine's name as people see it: its name in BOXES (the dashboard and the other machines use it), else
    the hostname."""
    import sbfed
    return sbfed.self_name(sb.boxes(CFG), sb.tailscale_ip4(), socket.gethostname())


T3_UNIT = "sb-t3.service"

T3_PROXY = "sb-t3-proxy.service"  # passes connections from that port to T3's own port


def user_env():
    return dict(os.environ, PATH=f"{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:{HOME}/go/bin:{HOME}/.cargo/bin",
                XDG_RUNTIME_DIR=f"/run/user/{ME.pw_uid}")


CLAUDE_TOKEN_RE = re.compile(r"sk-ant-oat01-[A-Za-z0-9_-]{20,300}")
FED_NUDGE = os.path.join(HOME, ".sharedbox", "fed-nudge")  # root's fed-sync copies logins to the other machines soon


def fed_nudge():
    try:
        os.makedirs(os.path.dirname(FED_NUDGE), exist_ok=True)
        with open(FED_NUDGE, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def tail(screen, n=4):
    screen = CLAUDE_TOKEN_RE.sub("sk-ant-…", screen)  # an error line never shows a token
    lines = [l.strip() for l in screen.splitlines()
             if l.strip() and "[login exited" not in l and "https://" not in l]
    return " / ".join(lines[-n:])[-400:] or "no output"


def portal_url():
    """The user's dashboard: the public site when there is one (works anywhere), else the tailnet page."""
    pub = sb.public_url(CFG)
    # the Tailscale IP, not the name: friends who joined this tailnet as shared-in users can't resolve it
    return f"{pub}/_box/me" if pub else f"http://{sb.tailscale_ip4() or socket.gethostname()}:{CFG['WEB_PORT']}/me"


FED_KEY = os.path.join(HOME, ".ssh", "id_treehouse")
FED_STATE = os.path.join(HOME, ".sharedbox", "boxes-state.json")


def fed_read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def fed_ssh(dest, cmd, input_text=None, timeout=120):
    import sbmulti
    return subprocess.run(["ssh", *sbmulti.SSH_OPTS, dest, cmd], input=input_text, capture_output=True, text=True,
                          timeout=timeout, stdin=None if input_text is not None else subprocess.DEVNULL)


def fed_reachable(dest, timeout=20):
    """Can this account sign in to that machine over SSH now. A machine that doesn't answer within timeout (on a slow
    or dropping network) is "no", like one that refuses: never an exception that ends the whole pass."""
    try:
        return fed_ssh(dest, "true", timeout=timeout).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def fed_remote_json(dest, cmd, input_text=None, timeout=120):
    try:
        r = fed_ssh(dest, cmd, input_text, timeout)
        return json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"ok": False, "error": "no answer"}


FED_HOSTS = os.path.join(sb.STATE_DIR, "fed", "known_hosts")     # root writes both from the signed rosters (fed-sync)
FED_ACCOUNTS = os.path.join(sb.STATE_DIR, "fed", "owner-accounts.json")


def fed_pinned(peer):
    """ssh arguments that reach exactly the linked machine `peer`, as this person's own account there, whatever a name in
    ~/.ssh/config points to: its address from BOXES, its host key from its signed roster. None while that isn't known."""
    ip, owner = sb.boxes(CFG).get(peer), sb.owner_account(CFG)
    user = (sb.read_json(FED_ACCOUNTS, {}) or {}).get(peer) if owner and owner.pw_uid == ME.pw_uid else ME.pw_name
    try:
        with open(FED_HOSTS) as f:
            known = any(ln.split(" ", 1)[0] == f"{peer},{ip}" for ln in f)
    except OSError:
        known = False
    if not ip or not known or not isinstance(user, str) or not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", user):
        return None
    opts = (f"HostName={ip}", f"User={user}", f"HostKeyAlias={peer}", f"UserKnownHostsFile={FED_HOSTS}", "GlobalKnownHostsFile=/dev/null",
            "KnownHostsCommand=none", "StrictHostKeyChecking=yes", "VerifyHostKeyDNS=no", "UpdateHostKeys=no", "ProxyCommand=none",
            "ControlMaster=no", "ControlPath=none", "RemoteCommand=none", "PermitLocalCommand=no", "ForwardAgent=no", "ClearAllForwardings=yes")
    return [x for o in opts for x in ("-o", o)]     # before every other option: ssh takes the first value it sees


def fed_send(peer, cmd, input_text=None, timeout=120):
    """fed_ssh for whatever carries or starts a sign-in. ValueError when it can't be sure which machine answers."""
    import sbmulti
    pin = fed_pinned(peer)
    if pin is None:
        raise ValueError(f"{peer} hasn't confirmed who it is yet. That happens by itself within a few minutes, once both machines have this version.")
    return subprocess.run(["ssh", *pin, *sbmulti.SSH_OPTS, peer, cmd], input=input_text, capture_output=True, text=True,
                          timeout=timeout, stdin=None if input_text is not None else subprocess.DEVNULL)


def fed_send_json(peer, cmd, input_text=None, timeout=120):
    try:
        r = fed_send(peer, cmd, input_text, timeout)
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except (OSError, subprocess.TimeoutExpired):
        return {"ok": False, "error": "no answer"}
    try:
        d = json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
        return d if isinstance(d, dict) else {"ok": False, "error": "no answer"}
    except ValueError:
        return {"ok": False, "error": "no answer"}


def fed_peers():
    """{box: ip} of this person's other machines that answer over SSH (from the last federation link pass)."""
    st = sb.read_json(FED_STATE, {}) or {}
    boxes = sb.boxes(CFG)
    return {p: boxes[p] for p, v in (st.get("peers") or {}).items() if p in boxes and isinstance(v, dict) and v.get("ssh")}


def projects_peers():
    """{box: ssh destination} for every other machine in BOXES (federation's `Host <box>` block, the owner account's alias, or
    user@ip: sbmulti.ssh_dest). {} when this is the only box."""
    import sbfed
    import sbmulti
    boxes = sb.boxes(CFG)
    me = sbfed.self_name(boxes, sb.tailscale_ip4(), socket.gethostname())
    return {n: sbmulti.ssh_dest(n, ip, ME.pw_name, HOME) for n, ip in boxes.items() if n != me}


def me_box():
    """This machine's name in BOXES (falls back to the hostname): the `box` column in ~/me/agents.db."""
    import sbfed
    return sbfed.self_name(sb.boxes(CFG), sb.tailscale_ip4(), socket.gethostname()) or socket.gethostname()


# Everything a person can press on their page, their agent can do from here: the same code paths (root's drop for
# what needs root, `box _portal`'s functions for what runs as this account), with --json for agents.

def emit(res, as_json, text=None):
    """Print a result for a person (text, or the message/error) or an agent (--json); exit 1 when it failed."""
    if as_json:
        print(json.dumps(res))
    elif res.get("ok"):
        print(text if text is not None else res.get("message") or "Done.")
    else:
        print(res.get("error") or "that didn't work", file=sys.stderr)
    if not res.get("ok"):
        sys.exit(1)


def stdin_json(cmd, want=dict):
    """The request another program sends a hidden command on stdin. Nothing, or something that isn't JSON of the
    expected kind (an ssh connection cut before it arrived), ends the command with a short note and exit 1, which
    every caller already reads as "no answer": not a traceback, and not a crash of treehouse."""
    try:
        v = json.load(sys.stdin)
    except ValueError:
        v = None
    if not isinstance(v, want):
        sys.exit(f"box {cmd}: no request arrived (it expects JSON on stdin from another treehouse program)")
    return v


def read_secret(prompt):
    """One line from stdin (piped), or typed without echo: secrets never go on the command line."""
    if sys.stdin.isatty():
        import getpass
        return getpass.getpass(prompt)
    return sys.stdin.readline()
