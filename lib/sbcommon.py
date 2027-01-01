"""Shared helpers for sharedbox: config, registry, cgroup reads, small utils.

Everything here is stdlib-only and safe to import from unprivileged code.
"""

import contextlib
import fcntl
import hashlib
import hmac
import json
import os
import pwd
import grp
import re
import subprocess
import tempfile
import threading
import time

import sbrunning

# NixOS keeps every command under /run/current-system/sw/bin (setuid ones under /run/wrappers/bin): treehouse's
# tools find them whatever PATH they were started with (a timer, a minimal service, a test harness)
for _d in ("/run/wrappers/bin", "/run/current-system/sw/bin"):
    if os.path.isdir(_d) and _d not in os.environ.get("PATH", "").split(":"):
        os.environ["PATH"] = os.environ.get("PATH", "/usr/bin:/bin") + ":" + _d
del _d

CONF_PATH = os.environ.get("SHAREDBOX_CONF", "/etc/sharedbox/sharedbox.conf")
TOOLS_LOCAL = "/etc/sharedbox/tools.local"   # sharedbox-tools' extra packages ("npm NAME@V")
STATE_DIR = os.environ.get("SHAREDBOX_STATE", "/var/lib/sharedbox")
SHARE_DIR = os.environ.get("SHAREDBOX_SHARE", "/usr/share/sharedbox")
LIB_DIR = os.environ.get("SHAREDBOX_LIB", "/usr/lib/sharedbox")
CGROUP_ROOT = "/sys/fs/cgroup"

REGISTRY = os.path.join(STATE_DIR, "users.json")
USAGE = os.path.join(STATE_DIR, "usage.json")
EVENTS = os.path.join(STATE_DIR, "events.jsonl")
SPOOL = os.path.join(STATE_DIR, "spool")
REQUESTS = os.path.join(STATE_DIR, "requests")
TOOLS_JSON = os.path.join(STATE_DIR, "tools.json")
# versioned coding agents: AGENTS_DIR/<slug>/<version>/ (npm prefix) + <slug>/current -> newest
AGENTS_DIR = os.environ.get("SHAREDBOX_AGENTS", "/opt/sharedbox/agents")
USER_STATE = os.path.join(STATE_DIR, "user-state")  # <user>/requests.json, notices.json (root writes)
AGENT_RENAMED = {"opencode-ai": "@opencode/cli"}   # npm packages that moved (opencode v2 = @opencode/cli)
# public front door (sharedbox-gate): invite records, keyed by sha256(token).
# Root writes them (0640 root:sharedbox); the gate and sharedbox-web only read them.
GATE_DIR = os.path.join(STATE_DIR, "gate")
ADMIN_DROP = os.path.join(STATE_DIR, "admin")          # 1733: admins drop requests (box invite), root acts
ADMIN_REPLIES = os.path.join(STATE_DIR, "admin-replies")  # 0711: root's answer, readable only by the asker
GATE_KINDS = ("invites",)
# group-owned shared servers (box shared): registry root writes (0644), and a drop box like ADMIN_DROP
# that friends and admins write to
SHARED_JSON = os.path.join(STATE_DIR, "shared.json")
SHARED_DROP = os.path.join(STATE_DIR, "shared-drop")        # 1733
SHARED_REPLIES = os.path.join(STATE_DIR, "shared-replies")  # 0711
# skills every account's agents see (symlinked into ~/.claude/skills and ~/.agents/skills):
# the ones shipped with sharedbox, then the ones admins publish with `box skills share` (those win)
SKILLS_BUILTIN = os.path.join(SHARE_DIR, "skills")
SKILLS_SHARED = os.path.join(STATE_DIR, "skills")
SKILL_NAME_RE = r"^[a-z0-9][a-z0-9-]{0,47}$"
SKILL_MAX_FILES, SKILL_MAX_BYTES = 40, 256 << 10
CF_CERTS_CACHE = os.path.join(GATE_DIR, "cf-certs.json")  # Cloudflare Access signing keys (root writes)
# the scheduled reboot's state while it waits for agents to finish a turn (root writes, 0644)
REBOOT_STATE = os.path.join(STATE_DIR, "reboot.json")
REBOOT_HOLD_STATE = os.path.join(STATE_DIR, "reboot-hold.json")

DEFAULTS = {
    # the name people see on pages, emails and broadcasts ("treehouse · <hostname>"). Commands, paths and
    # unit names stay sharedbox-*.
    "BRAND": "treehouse",
    # who may join: open | closed. Not set in the conf file + PUBLIC_MODE=cloudflare = closed
    # (invites only; see load_config)
    "JOIN_MODE": "open",
    "MAX_USERS": "25",
    "ADMIN_USERS": "",
    "FRIENDS_GROUP": "friends",
    "SSH_GROUP": "ssh-users",
    "SERVICE_USER": "sharedbox",
    "FRIEND_UID_MIN": "2000",
    "FRIEND_UID_MAX": "2999",
    # web dashboard + join page; "tailscale" = bind to this box's tailscale IPv4
    "WEB_BIND": "tailscale",
    "WEB_PORT": "8090",
    # the linked boxes on this tailnet, "name=tailscale-ip ..." (same line on every box)
    "BOXES": "",
    # primary: accounts are made here (invites, public site). secondary: copies the primary's accounts (same
    # uid, limits, keys) every 5 minutes, refuses invites (sharedbox-admin fed-sync; docs/multibox.md)
    "BOX_ROLE": "primary",
    # agent balancing (lib/sbbalance.py): thresholds for "this machine is struggling"; etc/sharedbox.conf explains
    "BALANCE": "1", "BALANCE_MEM_PSI": "10", "BALANCE_LOAD_PER_CORE": "1.5", "BALANCE_MIN_FREE_GB": "auto",
    "BALANCE_MAX_AGENTS": "auto", "BALANCE_CALM": "0.7", "BALANCE_CALM_MIN": "10",
    # agents of a project with its own database and app may start on another machine that has rehearsed running them
    # (lib/sbworkspace.py)
    "WORKSPACES": "0",
    # per-friend port block: PORT_BASE + index*PORT_BLOCK .. +PORT_BLOCK-1
    "PORT_BASE": "20000",
    "PORT_BLOCK": "100",
    # per-user resource limits (systemd slice properties). The same for everyone, the owner accounts included:
    # no CPU cap (CPUWeight shares CPU fairly when several people want it at once). Memory is dynamic:
    # MEMORY_LOW is each account's guaranteed share (the kernel takes memory back from whoever is above theirs
    # first), MEMORY_MAX=auto lets anyone use the whole box minus MEMORY_RESERVE while nobody else needs it.
    # No soft limit (MEMORY_HIGH=infinity): a soft limit stalls an account that reaches it instead of freeing
    # memory, which froze the owner account for 20 minutes on 2026-11-20. When memory really runs out,
    # systemd-oomd stops the cgroup causing it (OOM_PRESSURE_LIMIT for OOM_PRESSURE_SECONDS).
    # Changing them: sudo sharedbox-admin reapply
    "CPU_WEIGHT": "100",
    "IO_WEIGHT": "100",
    "MEMORY_LOW": "16G",
    "MEMORY_HIGH": "infinity",
    "MEMORY_MAX": "auto",
    "MEMORY_RESERVE": "3G",
    "MEMORY_SWAP_MAX": "4G",
    "OOM_PRESSURE_LIMIT": "80%",
    "OOM_PRESSURE_SECONDS": "30",
    "TASKS_MAX": "2048",
    # `box boost`: anyone may raise their own RAM to BOOST_MEMORY for BOOST_HOURS when the box has that much free
    "BOOST_MEMORY": "28G",
    "BOOST_HOURS": "4",
    # disk + cleanup policy
    "DISK_BUDGET_GB": "40",
    # a project (git repo directly in ~) untouched this long AND fully pushed to a remote is archived
    "PROJECT_TTL_DAYS": "20",
    "CACHE_TTL_DAYS": "30",
    # weekly safe cleanup (lib/sbweekly.py; the janitor runs it on this day, `box clean` on demand)
    "WEEKLY_CLEAN": "1",
    "WEEKLY_CLEAN_DAY": "Sun",
    "UV_CACHE_CLEAN_GB": "10",
    # `box run` project copies here (~/.sharedbox/mirror/) unused this many days go in the weekly clean; 0 = never.
    # With less than DISK_LOW_FREE_PCT free: after 2 days, checked every 6 hours
    "MIRROR_KEEP_DAYS": "7",
    "JOURNAL_KEEP_DAYS": "40",
    "JOURNAL_MAX_SIZE": "5G",
    "TMP_TTL_DAYS": "2",
    "SPARE_DRIVES": "auto",       # idle folders in /tmp go to a second drive (lib/sbdrives.py); off = only look
    "SPARE_DRIVES_SKIP": "",      # mount points to leave alone
    "WARN_DAYS": "3",
    # an expired project is moved to ~/.sharedbox/archive/ (restorable: `box restore NAME`) and deleted this
    # many days later; archives still count toward the disk budget and go first when someone is over it
    "ARCHIVE_DAYS": "14",
    "TUNE_EARLYOOM": "auto",
    # SOLO=1: a lean server for one person. No signups/invites (checked where each is used)
    "SOLO": "0",
    "OVER_BUDGET_GRACE_HOURS": "24",
    "DISK_LOW_FREE_PCT": "20",
    "DISK_CRITICAL_FREE_PCT": "10",
    # held back on the system's disk and let go when it is nearly full (lib/sbreserve.py): auto, a size (8G), off
    "DISK_RESERVE": "auto",
    # when the machine restarts for updates and on SCHEDULED_REBOOT_DAYS
    "REBOOT_TIME": "04:00",
    "SCHEDULED_REBOOT_DAYS": "Wed,Sun",
    # temporary reboot hold (`box reboot hold`): skip scheduled and update reboots until this
    # local time ("YYYY-MM-DD HH:MM"); clears itself once past
    "REBOOT_HOLD_UNTIL": "",
    # coding agents that aren't on npm (sharedbox-tools): name=<vendor update manifest, {arch} = amd64|arm64>#binaries.
    # A default so boxes installed before it get Antigravity without editing their conf; set it empty to opt out.
    "TOOLS_MANIFEST": "google/antigravity=https://antigravity-cli-auto-updater-974169037036.us-central1.run.app"
                      "/manifests/linux_{arch}.json#antigravity,agy",
    "TOOLS_ANDROID": "0",
    # preinstalled packages (services.treehouse.devbox.profile installs them): full (recommended, ~3.2 GB), minimal, off
    "TOOLS_PROFILE": "full",
    # full profile: modern tools that aren't distro packages (Biome, oxlint, pnpm, Bun, ast-grep, ruff, ty, DuckDB,
    # actionlint, typos); 0 = skip
    "TOOLS_MODERN": "1",
    "ANDROID_SDK_ROOT": "/opt/android-sdk",
    # the request agent (lib/sbreqagent.py): a headless Claude, run as the owner account with read-only tools,
    # decides every free-text request: does it, says it's already done,
    # declines it, or asks the owner. Root runs what it asks for only after a fixed blocklist, in a locked-down
    # unit. At most REQUEST_AGENT_DAILY reviews a day; past that, or when it can't run, the owner is emailed.
    "REQUEST_AGENT": "yes",
    "REQUEST_AGENT_MODEL": "opus",
    "REQUEST_AGENT_DAILY": "30",
    # `box install PKG` puts a package into the asker's own Nix profile right away; these never (globs)
    "REQUEST_NEVER": ("sudo doas polkit* pkexec openssh-server linux linux-lts linux-zen linux-hardened "
                      "linux-image* linux-headers* linux-modules* kernel* grub* systemd systemd-* libpam* shadow "
                      "passwd login apparmor* selinux* sssd* ufw iptables* nftables firewalld network-manager* "
                      "netplan* tailscale* cloudflared wireguard* openvpn* cron cron-* cronie at"),
    # hackathon mode (`box hackathon`): on until this local time ("YYYY-MM-DD HH:MM"); extra users besides the owner
    "HACKATHON_UNTIL": "",
    "HACKATHON_USERS": "",
    "REQUEST_OPEN_USERS": "",
    "REQUEST_OPEN_UNTIL": "",
    # email (weekly health report + urgent alerts)
    "MAIL_TO": "",
    # what reaches the owner right away: "all" (every report and alert, as before) or "quiet" (only emergencies
    # and decisions only a person can make; everything else waits for one daily digest at DIGEST_TIME, sent only
    # when there is something in it). The NixOS module defaults to quiet (docs/nixos.md section 5).
    "NOTIFY": "all",
    "DIGEST_TIME": "09",
    # on: health alerts, notes agents keep leaving (`box issue`) and the owner account's servers that keep failing go to one
    # agent thread per problem (lib/sbproblems.py, `box problems`); the owner gets only emergencies and decisions, no
    # reports and no digest. The same on every linked machine.
    "PROBLEM_AGENT": "off",
    "PROBLEM_STEWARDS": "off",
    # the machine that can reach the owner by phone when the main one is dead (lib/sbemergency.py): it gets a copy of the
    # Telegram bot's token. Empty: none. Set on the main machine (`box problems standby NAME`).
    "EMERGENCY_STANDBY": "",
    "MAIL_FROM": "",
    "SMTP_HOST": "smtp.gmail.com",
    "SMTP_PORT": "587",
    "SMTP_USER": "",
    "SMTP_PASSWORD_FILE": "/etc/sharedbox/smtp-password",
    "HEALTH_REPORT_TIME": "Mon 09:00",
    # box telemetry (lib/sbtelemetry.py, sampled every minute by sharedbox-health): 0 turns it off. Minute rows
    # are kept TELEMETRY_RAW_DAYS, hourly roll-ups and events TELEMETRY_KEEP_DAYS; the file is capped at
    # TELEMETRY_MAX_MB (each account's own copy at TELEMETRY_USER_MAX_MB), oldest minute days going first
    "TELEMETRY": "1",
    "TELEMETRY_RAW_DAYS": "14",
    "TELEMETRY_KEEP_DAYS": "400",
    "TELEMETRY_MAX_MB": "1024",
    "TELEMETRY_USER_MAX_MB": "128",
    # public front door (sharedbox-gate behind Cloudflare Tunnel + Access); empty PUBLIC_URL = off
    "PUBLIC_URL": "",
    "PUBLIC_UPTIME": "off",
    "PUBLIC_UPTIME_TEAM": "",
    "GATE_PORT": "8091",
    # where friends' T3 Code listens, as seen from the gate: "tailscale" = this box's Tailscale IPv4
    # (that's what `box t3` binds T3 to), or an explicit address
    "GATE_BACKEND_HOST": "tailscale",
    "INVITE_DAYS": "7",
    # how `invite` picks a username when none is given: "email" (from the email or note) or "lotr"
    "AUTO_USERNAMES": "email",
    # Public access requires Cloudflare Tunnel + Access; anything else disables the gate.
    "PUBLIC_MODE": "",
    "CF_ACCOUNT_ID": "",
    "CF_TEAM_DOMAIN": "",
    "CF_ACCESS_AUD": "",
    "CF_TUNNEL_ID": "",
    "CF_ACCESS_APP_ID": "",
    "CF_ACCESS_POLICY_ID": "",
    "CF_OWNER_EMAILS": "",
    # most emails allowed through Cloudflare Access (Zero Trust Free = 50 users; stay well under, never pay)
    "CF_SEAT_LIMIT": "40",
    # port of the owner T3 Code on GATE_BACKEND_HOST; set it to let CF_OWNER_EMAILS open it on the public site
    "OWNER_T3_PORT": "",
    # another T3 of the owner account for the public site to open and sign in to instead: its port and its home folder,
    # "3775 /home/old" (a T3 that moved here from another machine). The one on OWNER_T3_PORT stays as it is. Empty: that one
    "OWNER_SITE_T3": "",
    # this machine's checkout of treehouse, if it has one: where the owner account's crash fixer works (lib/sbcrash.py)
    "UPDATE_SOURCE": "",
    # every night ~02:30 the newest release on GitHub when it is newer (lib/sharedbox-update). 0 = only the owner dashboard's
    # "Update treehouse" button. UPDATE_FOLLOW=nightly: the nightly test releases of main too
    "AUTO_UPDATE": "1",
    # automatic backups (lib/sbbackupauto.py). Empty = nobody chose, the same as off: a machine from before this
    # setting keeps what it has. New installs start with "on" (etc/sharedbox.conf)
    "BACKUP_AUTO": "",
    # how often this machine backs up (BACKUP_EVERY) and the hour one of them starts (0-23, local time)
    "BACKUP_EVERY_HOURS": "1",
    "BACKUP_START_HOUR": "0",
    # history = days, weeks and months; newest = one backup of each machine (`box backup keep`)
    "BACKUP_KEEP": "history",
    "UPDATE_FOLLOW": "releases",
    # serve group servers on the public site (/s/NAME/)? Off: any member can edit a group server's code, and on the
    # same site as everyone's T3 Code a malicious script there could act as whoever opens it. Tailnet links only.
    "SHARED_PUBLIC_LINKS": "no",
    "OWNER_T3_USER": "",   # account that runs that T3 (default: the first ADMIN_USERS)
    # T3 Code release channel for every account on this box (the owner account too): stable = npm's `latest` release, and
    # /etc/t3code/policy.json makes T3 refuse nightly/preview builds (the desktop app's "update server" included);
    # nightly = npm's `nightly` tag. A new version reaches a running T3 when it restarts while idle (below).
    "T3_CHANNEL": "stable",
    # a T3 Code with no client connected and no agent work for this many hours goes to sleep (its socket stays, so
    # the next visit wakes it in a few seconds). Never during hackathon mode or while anything runs. 0 = never.
    "T3_IDLE_STOP_HOURS": "1",
    # more home folders whose agent sessions go into their account's ~/me (space-separated): a T3 that moved here from another
    # machine and kept its old home, e.g. /home/old. Read by the account that owns the folder (lib/sbme.py more_homes). Empty: none
    "ME_MORE_HOMES": "",
    # database containers nobody used for this long (no outside connection, no agent working on their project)
    # are stopped (lib/sbdbidle.py); 0 = never
    "DB_IDLE_STOP_HOURS": "2",
    # the smart janitor (lib/sbsweep.py, `sharedbox-janitor sweep` every 2 minutes): what finished agent sessions
    # left running, test containers whose command is gone, zombie processes, stuck checks. report = only show it
    # (box janitor, the dashboard); act = also stop what has proof it's a leftover, after its waiting time;
    # off = don't look. Waiting times: dead for JANITOR_LEFTOVER_MIN minutes and idle, or nobody connected to
    # it for JANITOR_SERVER_IDLE_HOURS if it listens on a port.
    "JANITOR_MODE": "report", "JANITOR_LEFTOVER_MIN": "30", "JANITOR_SERVER_IDLE_HOURS": "2",
    # agent scratch in /tmp (RAM): a Claude Code session's scratch folder nothing changed in for this many hours is
    # deleted (a /tmp/.pnpm-store after 12 hours with no pnpm running); the janitor tick, hourly. 0 = never
    "SCRATCH_CLEAN_HOURS": "4",
    "DOCKER_JOB_SLOTS": "auto", "DOCKER_JOB_MEM": "auto", "DOCKER_MEMORY_MAX": "auto",
    # heavy checks (test runs, type checks, lints, builds) that may run at once on the machine; more wait their turn
    # (lib/sharedbox-checkq). auto = half the cores, at least 2; 0 = no queue. A check holds its slot at most
    # CHECK_HOLD_MAX_MIN minutes (long builds and hung runs can't block the queue)
    "CHECK_SLOTS": "auto", "CHECK_HOLD_MAX_MIN": "30",
    # checks that run on another machine by themselves when that gave the same result sooner (lib/sbroute.py):
    # any of "pure" (type checks, lints) and "test"; "off" = none
    "BROWSER_SLOTS": "auto",
    # a new git worktree gets the packages its project has in the main checkout (lib/sharedbox-fresh-copy); 0 = no
    "FRESH_COPY_INSTALL": "1",
    "ROUTE_CHECKS": "pure test",
    # a T3 on an older version than the box's restarts once nothing has run in it for this many minutes
    "T3_RESTART_QUIET_MIN": "20",
    # the owner T3 under `box t3`: sb-t3.socket holds the public port (OWNER_T3_PORT, else 3773) and T3 itself
    # listens on this one (empty = the public port + 1)
    "OWNER_T3_INNER_PORT": "",
    "CF_TOKEN_FILE": "/etc/sharedbox/cloudflare-token",
    "CF_TUNNEL_ENV": "/etc/sharedbox/cloudflared.env",
    "CF_SESSION_HOURS": "720",
    # SSH through Cloudflare (friends' laptops: `ssh treehouse` via `cloudflared access ssh`, no VPN). Written by
    # `sharedbox-admin cloudflare setup|ssh`; set SSH_HOST before that to pick the hostname, or "off".
    "SSH_HOST": "",
    "CF_SSH_APP_ID": "",
    # Telegram bot (sbtelegram.py): the token from @BotFather; set it on the owner dashboard or with
    # `sharedbox-admin telegram setup` (reads it from stdin)
    "TELEGRAM_TOKEN_FILE": "/etc/sharedbox/telegram-token",
    # group-owned shared servers (box shared): code in SHARED_DIR/NAME, every friend and admin may edit and
    # run it; each runs as SHARED_USER (no login, not in FRIENDS_GROUP/SSH_GROUP) in one slice capped below
    "SHARED_USER": "sbshared",
    "SHARED_GROUP": "sbshared",
    "SHARED_DIR": "/srv/shared",
    "SHARED_PORT_BASE": "19000",
    "SHARED_PORT_COUNT": "100",
    "SHARED_MAX": "20",
    "SHARED_MEMORY_MAX": "4G",
    "SHARED_CPU_QUOTA": "200%",
    # Successor rule (lib/sbsuccessor.py): automatic failover of the main role. Off by default.
    # off | watch (logs what it would do, never switches) | active (takes over after SUCCESSOR_WAIT_MIN)
    "SUCCESSOR_MODE": "off",
    "SUCCESSOR_WAIT_MIN": "10",
    "SUCCESSOR_WITNESS": "",
    # Copying chats and projects between machines is a separate setting and off by default.
    "SUCCESSOR_COPIES": "off",
    "SUCCESSOR_STANDBY": "",  # only this linked secondary may automatically pull the T3 history for the site owner account
    # Usage-aware subscription router (lib/sbrouter.py) and thread successor (lib/sbroutermoves.py): off by default.
    "ROUTER": "0",
    "ROUTER_SUCCESSOR": "off",
    "ROUTER_HANDOFF": "pickup",
}


BACKUP_EVERY = (1, 2, 3, 4, 6, 8, 12, 24)   # what divides a day, so backups start at the same hours every day


def backup_every(cfg):
    """Hours between two backups; anything that isn't a choice counts as every hour (never fewer backups by a typo)."""
    v = str(cfg.get("BACKUP_EVERY_HOURS") or "").strip()
    return int(v) if v in map(str, BACKUP_EVERY) else 1


def backup_start(cfg):
    v = str(cfg.get("BACKUP_START_HOUR") or "").strip()
    return int(v) if v in map(str, range(24)) else 0


def backup_hours(cfg):
    """The hours of the day (local time) at which a backup starts."""
    every = backup_every(cfg)
    return sorted((backup_start(cfg) + i * every) % 24 for i in range(24 // every))


def backup_often(cfg):
    """"every hour", "every 12 hours (01:00, 13:00)", "once a day (01:00)"."""
    every = backup_every(cfg)
    if every == 1:
        return "every hour"
    return (("once a day" if every == 24 else f"every {every} hours")
            + " (" + ", ".join(f"{h:02d}:00" for h in backup_hours(cfg)) + ")")


def backup_slot(cfg, now):
    """When the newest backup that should exist by now was due to start. Local hours; when the clocks
    skip one of them, that backup is left out and the next one runs as usual."""
    hours = backup_hours(cfg)
    lt = time.localtime(now)
    t = now - lt.tm_min * 60 - lt.tm_sec
    while time.localtime(t).tm_hour not in hours:
        t -= 3600
    return int(t)


def load_config(path=CONF_PATH):
    cfg = dict(DEFAULTS)
    explicit = set()
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                # Retired features: leave old live config lines inert.
                if k.strip().startswith(("TRAP_", "CANARY_")):
                    continue
                cfg[k.strip()] = v.strip().strip('"').strip("'")
                explicit.add(k.strip())
    except FileNotFoundError:
        pass
    # behind Cloudflare Access only invited emails get in at all, so self-signup makes no sense there:
    # invites only, unless the owner chose otherwise in the conf file
    if "JOIN_MODE" not in explicit and (cfg.get("PUBLIC_MODE") or "").strip().lower() == "cloudflare":
        cfg["JOIN_MODE"] = "closed"
    apply_hackathon(cfg)
    if solo(cfg):
        cfg.update(SOLO_OVERRIDES)
    return cfg


# ---------- hackathon mode: one switch for "develop freely" ----------
# HACKATHON_UNTIL="YYYY-MM-DD HH:MM" (local time, in the future) turns it on; it ends by itself at that time.
# While on: package requests from the owner and HACKATHON_USERS skip the deny list and
# limits (REQUEST_NEVER still applies). `box hackathon on|off|status`.
# SOLO=1: one person, no friends. Self-signup and invites are off.
SOLO_OVERRIDES = {"JOIN_MODE": "closed", "MAX_USERS": "0"}


def solo(cfg):
    return (cfg.get("SOLO") or "").strip().lower() in ("1", "yes", "true", "on")


def parse_local_time(text):
    """"YYYY-MM-DD HH:MM" local time -> epoch seconds, or None."""
    try:
        return time.mktime(time.strptime((text or "").strip(), "%Y-%m-%d %H:%M"))
    except ValueError:
        return None


def hackathon_until(cfg, now=None):
    """Epoch when hackathon mode ends, or None when it's off (unset, malformed or past)."""
    until = parse_local_time(cfg.get("HACKATHON_UNTIL"))
    return until if until and (now or time.time()) < until else None


def apply_hackathon(cfg, now=None):
    """Overlay hackathon mode onto a loaded config (in place). cfg["HACKATHON"] = "1" while it's on."""
    if not hackathon_until(cfg, now):
        cfg["HACKATHON"] = ""
        return cfg
    cfg["HACKATHON"] = "1"
    owner = (cfg.get("OWNER_T3_USER") or "").strip() or next(iter(admin_users(cfg)), "")
    names = re.split(r"[\s,]+", " ".join((cfg.get("REQUEST_OPEN_USERS") or "", owner,
                                         cfg.get("HACKATHON_USERS") or "")))
    cfg["REQUEST_OPEN_USERS"] = " ".join(dict.fromkeys(n for n in names if n))
    cfg["REQUEST_OPEN_UNTIL"] = cfg["HACKATHON_UNTIL"].strip()
    return cfg


def hackathon_reconcile(cfg):
    """Record hackathon mode transitions. Returns
    "on"/"off" when it acted, None when nothing changed. Called by the janitor's tick timer and `box hackathon`."""
    path = os.path.join(STATE_DIR, "hackathon.json")
    active = cfg.get("HACKATHON") == "1"
    st = read_json(path, {}) or {}
    if bool(st.get("active")) == active:
        # off, but servers paused for it are still waiting (their start failed last time): try them again
        if not active and os.geteuid() == 0 and (read_json(os.path.join(STATE_DIR, HACKATHON_PAUSED), {}) or {}).get(
                "paused"):
            try:
                moved = hackathon_servers(cfg, False)
            except Exception:  # noqa: BLE001 - tried again at the next tick
                return None
            return f"off ({moved})" if moved else None
        return None
    write_json(path, {"active": active, "ts": int(time.time()), "until": cfg.get("HACKATHON_UNTIL", "")},
               mode=0o644)
    log_event("hackathon_on" if active else "hackathon_off", None, until=cfg.get("HACKATHON_UNTIL", ""))
    try:
        moved = hackathon_servers(cfg, active)
    except Exception as e:  # noqa: BLE001 - pausing servers must never block the switch itself
        moved = f"servers: {e!r}"
    return ("on" if active else "off") + (f" ({moved})" if moved else "")


HACKATHON_PAUSED = "hackathon-paused.json"  # in STATE_DIR: {"paused": {user: ["sb-NAME.service"]}, "ts", "retry_since"}
HACKATHON_RETRY_HOURS = 24   # after hackathon mode, a paused server whose start keeps failing is tried this long


def hackathon_candidates(cfg):
    """Root: [{"user", "name", "about"}] of the `box serve` servers hackathon mode would pause (their owner allowed it,
    not keep running), for the owner Settings tab, before they turn it on."""
    out = []
    for user, (uid, _rec) in sorted(limited_accounts(cfg).items()):
        try:
            home = pwd.getpwnam(user).pw_dir
            files = os.listdir(os.path.join(home, ".config", "systemd", "user"))
        except (KeyError, OSError):
            continue
        for fn in sorted(files):
            if not re.fullmatch(r"sb-[A-Za-z0-9][A-Za-z0-9_-]{0,39}\.service", fn) or fn in (
                    "sb-t3.service", "sb-t3-proxy.service"):
                continue
            m = sbrunning.server_meta(home, fn[3:-8], uid)
            if m.get("hackathon") == "pause" and not m.get("keep"):
                out.append({"user": user, "name": fn[3:-8], "about": printable(str(m.get("about") or ""))[:160]})
    return out[:100]


def hackathon_servers(cfg, active):
    """Root, at a hackathon mode transition: on -> stop every `box serve` server whose owner allowed it
    (`box serve hackathon NAME pause`; never one marked keep running), off -> start exactly those again.
    Only `stop`, not `disable`: a reboot brings them back like any server. Returns a short summary or ""."""
    if os.geteuid() != 0:
        return ""
    path = os.path.join(STATE_DIR, HACKATHON_PAUSED)
    st = read_json(path, {}) or {}

    def sctl(user, *args):
        return subprocess.run(["systemctl", "--user", f"--machine={user}@.host", *args], capture_output=True,
                              text=True, timeout=60)
    n = 0
    if active:
        paused = dict(st.get("paused") or {})
        for user, (uid, _rec) in sorted(limited_accounts(cfg).items()):
            try:
                home = pwd.getpwnam(user).pw_dir
                files = os.listdir(os.path.join(home, ".config", "systemd", "user"))
            except (KeyError, OSError):
                continue
            for fn in sorted(files):
                if not re.fullmatch(r"sb-[A-Za-z0-9][A-Za-z0-9_-]{0,39}\.service", fn) or fn in (
                        "sb-t3.service", "sb-t3-proxy.service"):
                    continue
                m = sbrunning.server_meta(home, fn[3:-8], uid)
                if m.get("hackathon") != "pause" or m.get("keep"):
                    continue
                if sctl(user, "is-active", fn).stdout.strip() != "active":
                    continue
                if sctl(user, "stop", fn).returncode == 0:
                    paused.setdefault(user, [])
                    if fn not in paused[user]:
                        paused[user].append(fn)
                    log_event("hackathon_paused", user, server=fn[3:-8])
                    n += 1
        write_json(path, {"paused": paused, "ts": int(time.time())}, mode=0o644)
        return f"paused {n} server{'s' if n != 1 else ''}" if n else ""
    # A start that failed stays here and the next tick tries it again (hackathon_reconcile), for up to
    # HACKATHON_RETRY_HOURS. A server removed since (`box serve rm`: its unit file is gone), one its owner stopped
    # since (`box serve stop` disables it) or an account that's gone is dropped: a deliberate stop stands.
    left, now = {}, int(time.time())
    since = st.get("retry_since") if isinstance(st.get("retry_since"), int) else now
    give_up = now - since >= HACKATHON_RETRY_HOURS * 3600
    for user, units in sorted((st.get("paused") or {}).items()):
        try:
            unit_dir = os.path.join(pwd.getpwnam(user).pw_dir, ".config", "systemd", "user")
        except KeyError:
            continue
        for fn in units if isinstance(units, list) else []:
            if isinstance(fn, str) and re.fullmatch(r"sb-[A-Za-z0-9][A-Za-z0-9_-]{0,39}\.service", fn):
                if not os.path.isfile(os.path.join(unit_dir, fn)):
                    continue
                try:
                    if sctl(user, "is-enabled", fn).stdout.strip() in ("disabled", "masked", "masked-runtime"):
                        continue
                    ok = sctl(user, "start", fn).returncode == 0
                except (OSError, subprocess.SubprocessError):
                    ok = False
                if ok:
                    log_event("hackathon_resumed", user, server=fn[3:-8])
                    n += 1
                elif give_up:
                    log_event("hackathon_resume_failed", user, server=fn[3:-8])
                else:
                    left.setdefault(user, []).append(fn)
    write_json(path, {"paused": left, "ts": now} | ({"retry_since": since} if left else {}), mode=0o644)
    return f"started {n} paused server{'s' if n != 1 else ''} again" if n else ""


def brand(cfg):
    return (cfg.get("BRAND") or "").strip() or "treehouse"


def brand_host(cfg):
    """"treehouse · birchbox": the name on pages and emails, with this machine's name second."""
    import socket
    return f"{brand(cfg)} · {socket.gethostname()}"


def cfg_bool(cfg, key):
    return str(cfg.get(key, "")).strip().lower() in ("1", "yes", "true", "on")


def cfg_int(cfg, key):
    return int(cfg[key])


def admin_users(cfg):
    return [u.strip() for u in cfg["ADMIN_USERS"].split(",") if u.strip()]


# ---------- T3 Code: one release channel, idle restarts and sleep (lib/box `_t3-tick`, janitor tick) ----------

T3_POLICY = os.environ.get("SHAREDBOX_T3_POLICY", "/etc/t3code/policy.json")  # T3 reads this machine-wide file
T3_STATE = os.path.join(STATE_DIR, "t3.json")   # root writes after each tick: every account's T3 version + state
T3_VERSION_RE = re.compile(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?")


def t3_channel(cfg):
    return "nightly" if str(cfg.get("T3_CHANNEL") or "").strip().lower() == "nightly" else "stable"


def t3_policy(cfg):
    """T3's managed policy document (schemaVersion 1). Only `limits.updates` is set: with allowNightly false every
    T3 on the box (the owner desktop app asking the server to update included) refuses nightly/preview builds.
    Nothing else changes; T3 shows "Managed by <brand>" next to updates."""
    doc = {"schemaVersion": 1, "organization": brand(cfg),
           "limits": {"updates": {"mode": "auto", "allowNightly": t3_channel(cfg) == "nightly"}}}
    url = public_url(cfg)
    if url:
        doc["supportUrl"] = url + "/_box/me"
    return doc


def write_t3_policy(cfg, path=None):
    """Write /etc/t3code/policy.json (root). A policy someone else wrote (another organization) is left alone.
    Returns what happened, for the log."""
    path = path or T3_POLICY
    want = t3_policy(cfg)
    cur = read_json(path, None) if os.path.exists(path) else None
    if os.path.exists(path) and not (isinstance(cur, dict) and cur.get("organization") == want["organization"]):
        return f"left {path} alone: it was written by someone else"
    if cur == want:
        return ""
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    write_json(path, want, mode=0o644)
    return f"wrote {path} (T3 channel: {t3_channel(cfg)})"


def t3_box_version():
    """The T3 Code version the box installed for everyone (/opt/sharedbox/agents/t3/current), or ""."""
    try:
        v = os.path.basename(os.readlink(os.path.join(AGENTS_DIR, "t3", "current")))
    except OSError:
        return ""
    return v if T3_VERSION_RE.fullmatch(v) else ""


def tcp_clients(port, procnet="/proc/net"):
    """Established TCP connections to local `port` (any address): open T3 tabs and apps, through the gate or the
    wake-up proxy. Read from /proc/net/tcp{,6}, which every account may read."""
    n = 0
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(procnet, name)) as f:
                next(f, None)
                for line in f:
                    cols = line.split()
                    if len(cols) > 3 and cols[3] == "01" and cols[1].rsplit(":", 1)[-1].upper() == f"{port:04X}":
                        n += 1
        except OSError:
            pass
    return n


def tcp_listening(port, procnet="/proc/net"):
    """Something listens on local TCP `port` (any address, any account), from /proc/net/tcp{,6}."""
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(procnet, name)) as f:
                next(f, None)
                for line in f:
                    cols = line.split()
                    if len(cols) > 3 and cols[3] == "0A" and cols[1].rsplit(":", 1)[-1].upper() == f"{port:04X}":
                        return True
        except OSError:
            pass
    return False


# ---------- json files ----------

def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def tools_profile(cfg):
    """TOOLS_PROFILE: full (default, recommended), minimal or off."""
    p = str(cfg.get("TOOLS_PROFILE") or "full").strip().lower()
    return p if p in ("full", "minimal", "off") else "full"


def modern_tools_on(cfg):
    """The modern tools outside the distro (sharedbox-tools MODERN_NPM/MODERN_UV): full profile and TOOLS_MODERN."""
    off = str(cfg.get("TOOLS_MODERN", "1")).strip().lower() in ("0", "no", "off", "")
    return tools_profile(cfg) == "full" and not off


def open_lock(path, mode=0o600):
    """An fd for flock on `path`, created `mode` (0600) and never through a symlink. flock works on a read-only
    handle, so a lock file other accounts can open is one they can hold forever: root's lock files must be 0600.
    An existing file with looser bits that this process owns is tightened (fds opened before stay open: install.sh
    replaces such files once)."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        st = os.fstat(fd)
        if st.st_mode & 0o7777 != mode and st.st_uid == os.geteuid():
            os.fchmod(fd, mode)
    except OSError:
        os.close(fd)
        raise
    return fd


_lock_threads = {}
_lock_threads_mu = threading.Lock()


@contextlib.contextmanager
def file_lock(path, wait=None, poll=0.2, mode=0o600, sleep=time.sleep):
    """Exclusive lock on `path` for this thread and this process: one thread here (flock alone doesn't keep a
    process's threads apart) and one process at a time. wait=None waits forever; otherwise raises TimeoutError
    after `wait` seconds (wait=0: one try). The file is made by open_lock (0600, no symlinks)."""
    with _lock_threads_mu:
        tl = _lock_threads.setdefault(os.path.abspath(path), threading.Lock())
    deadline = None if wait is None else time.monotonic() + wait
    if not tl.acquire(timeout=-1 if wait is None else max(0, wait)):
        raise TimeoutError(f"{path} is busy")
    try:
        fd = open_lock(path, mode)
        try:
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | (0 if deadline is None else fcntl.LOCK_NB))
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(f"{path} is busy") from None
                    sleep(poll)
            try:
                yield fd
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    finally:
        tl.release()


def write_json(path, data, mode=0o644, owner=None):
    """Atomic write via tmp file + rename in the same directory.

    chmod/chown go through the fd: `d` may be writable by a less-privileged user (the spool),
    who could swap the tmp name for a symlink before a path-based chown.
    """
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fchmod(f.fileno(), mode)
            if owner is not None:
                os.fchown(f.fileno(), owner[0], owner[1])
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def write_json_durable(path, data, mode=0o644, owner=None):
    """Power-loss-safe atomic JSON write: fsync file, atomic replace, fsync parent directory."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
            os.fchmod(f.fileno(), mode)
            if owner is not None:
                os.fchown(f.fileno(), owner[0], owner[1])
        os.replace(tmp, path)
        try:
            dfd = os.open(d, os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError:
            pass
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def agent_slug(name):
    """'@anthropic-ai/claude-code' -> 'anthropic-ai+claude-code' (a directory name)"""
    return name.lstrip("@").replace("/", "+")


def log_event(kind, user=None, **fields):
    rec = {"ts": int(time.time()), "kind": kind, "user": user}
    rec.update(fields)
    try:
        with open(EVENTS, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except OSError:
        pass


def recent_events(n=50):
    try:
        with open(EVENTS) as f:
            lines = f.readlines()[-n:]
    except FileNotFoundError:
        return []
    out = []
    for l in lines:
        try:
            out.append(json.loads(l))
        except json.JSONDecodeError:
            pass
    return out


DOCKER_CLI = ("/run/current-system/sw/bin/docker", "/usr/bin/docker", "/usr/local/bin/docker", "/bin/docker")


def real_docker(paths=DOCKER_CLI):
    """The Docker command itself, or None. Never treehouse's own `docker` (bin/sharedbox-docker), which waits for a slot: on
    NixOS /usr/bin/docker is that one too (envfs), and called from a service it only answers "cannot execute"."""
    for p in paths:
        if os.access(p, os.X_OK) and os.path.basename(os.path.realpath(p)) != "sharedbox-docker":
            return p
    return None


# ---------- registry ----------

def registry():
    """users.json. Only a missing file means nobody: a damaged one is read from the copy beside it, and with neither
    this raises, because "no friends" would suspend everybody on the linked machines."""
    for path in (REGISTRY, REGISTRY + ".copy"):
        try:
            with open(path) as f:
                d = json.load(f)
            if isinstance(d, dict) and isinstance(d.get("users"), dict):
                return d
        except FileNotFoundError:
            if path == REGISTRY:
                return {"users": {}}
        except ValueError:
            pass
    raise RuntimeError(f"{REGISTRY} is damaged, and so is the copy beside it")


def friend_users(reg=None):
    """username -> record, for users that still exist on the system."""
    reg = reg or registry()
    out = {}
    for name, rec in reg.get("users", {}).items():
        try:
            pw = pwd.getpwnam(name)
        except KeyError:
            continue
        rec = dict(rec)
        rec["uid"] = pw.pw_uid
        rec["gid"] = pw.pw_gid
        rec["home"] = pw.pw_dir
        out[name] = rec
    return out


def port_range(cfg, uid):
    idx = uid - cfg_int(cfg, "FRIEND_UID_MIN")
    base = cfg_int(cfg, "PORT_BASE") + idx * cfg_int(cfg, "PORT_BLOCK")
    return base, base + cfg_int(cfg, "PORT_BLOCK") - 1


def service_ports(cfg, uids=()):
    """Ports people sign in through: the website, its front door, the backup server, the owner T3 and the T3 of every account in
    `uids` (first and last port of its block: what people open, and what T3 listens on once it is awake). A program of
    another account on one of them, while its service restarts or sleeps, would be handed other people's sign-ins."""
    out = {cfg_int(cfg, "WEB_PORT"), cfg_int(cfg, "GATE_PORT")}
    if str(cfg.get("BACKUP_SERVE_PORT") or "8484").isdigit():
        out.add(int(cfg.get("BACKUP_SERVE_PORT") or 8484))
    pub, inner = (str(cfg.get(k) or "").strip() for k in ("OWNER_T3_PORT", "OWNER_T3_INNER_PORT"))
    pub = int(pub) if pub.isdigit() else 3773
    out |= {pub, int(inner) if inner.isdigit() else pub + 1, owner_site_t3(cfg)[0] or pub}
    for uid in uids:
        out |= set(port_range(cfg, uid))
    return sorted(p for p in out if 0 < p < 65536)


LIMIT_KEYS = ("CPU_WEIGHT", "IO_WEIGHT", "MEMORY_LOW", "MEMORY_HIGH", "MEMORY_MAX", "MEMORY_SWAP_MAX", "TASKS_MAX",
              "DISK_BUDGET_GB")


def auto_memory_max(cfg):
    """MEMORY_MAX=auto: the whole box minus MEMORY_RESERVE (rounded down to 256M), never below 1G."""
    total = 0
    for line in (_read("/proc/meminfo") or "").splitlines():
        if line.startswith("MemTotal:"):
            total = int(line.split()[1]) * 1024
    reserve = parse_size(cfg.get("MEMORY_RESERVE") or "3G") or 0
    step = 256 << 20
    return max(1 << 30, (total - reserve) // step * step)


def mem_total_bytes():
    for line in (_read("/proc/meminfo") or "").splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) * 1024
    return 0


def docker_job_slots(cfg, total=None):
    """Test/build containers that may run at once on the machine (bin/sharedbox-docker, which computes the same):
    DOCKER_JOB_SLOTS, auto = one per 6 GB of RAM, at least 1; 0 = no limit."""
    v = str(cfg.get("DOCKER_JOB_SLOTS") or "auto").strip().lower()
    if v.isdigit():
        return int(v)
    total = mem_total_bytes() if total is None else total
    return max(1, total // (6 << 30))


def docker_job_mem(cfg, total=None):
    """Memory ceiling of one test/build container, e.g. "7g": DOCKER_JOB_MEM, auto = a quarter of the RAM, >= 4g."""
    v = str(cfg.get("DOCKER_JOB_MEM") or "auto").strip().lower()
    if v != "auto" and parse_size(v):
        return v
    total = mem_total_bytes() if total is None else total
    return f"{max(4, total // (4 << 30))}g"


def docker_memory_max(cfg, total=None, account=False):
    """Bytes all containers of one Docker may use together (containers.slice): DOCKER_MEMORY_MAX, auto = 60% of the
    RAM; None = no limit. account: an account's own Docker, which also leaves that account 2 GB for T3 and agents."""
    v = str(cfg.get("DOCKER_MEMORY_MAX") or "auto").strip().lower()
    if v in ("0", "off", "no", "false", "infinity"):
        return None
    step = 256 << 20
    n = parse_size(v) if v != "auto" else None
    n = n or (mem_total_bytes() if total is None else total) * 6 // 10
    if account:
        n = min(n, (parse_size(user_limits(cfg)["MEMORY_MAX"]) or n + (2 << 30)) - (2 << 30))
    return max(1 << 30, n // step * step)


def user_slice_low(cfg):
    """Protection all accounts share (user.slice MemoryLow): the machine minus twice the reserve (the machine's own services:
    sshd, Tailscale, the website) minus what group servers may use, so under pressure those aren't the only things
    the kernel takes memory from. Never below one account's MEMORY_LOW."""
    total = 0
    for line in (_read("/proc/meminfo") or "").splitlines():
        if line.startswith("MemTotal:"):
            total = int(line.split()[1]) * 1024
    reserve = parse_size(cfg.get("MEMORY_RESERVE") or "3G") or 0
    shared = parse_size(cfg.get("SHARED_MEMORY_MAX") or "0") or 0
    one = min(parse_size(cfg.get("MEMORY_LOW") or "0") or 0, auto_memory_max(cfg))
    step = 256 << 20
    return max(one, min(auto_memory_max(cfg), (total - 2 * reserve - shared) // step * step), 0)


def user_limits(cfg, rec=None):
    """The account's limits with MEMORY_MAX=auto worked out (systemd needs a number)."""
    lim = {k: cfg.get(k, "") for k in LIMIT_KEYS}
    if rec:
        lim.update({k: v for k, v in rec.get("limits", {}).items() if k in LIMIT_KEYS})
    if str(lim.get("MEMORY_MAX", "")).strip().lower() == "auto":
        lim["MEMORY_MAX"] = f"{auto_memory_max(cfg) >> 20}M"
    # a guarantee above what the account may use at all means nothing (16G on an 8 GB machine): at most MEMORY_MAX
    try:
        low, top = parse_size(lim.get("MEMORY_LOW") or ""), parse_size(lim.get("MEMORY_MAX") or "")
    except ValueError:
        low = top = None
    if low and top and low > top:
        lim["MEMORY_LOW"] = lim["MEMORY_MAX"]
    return lim


def memory_guaranteed(lim):
    """Bytes of the account's guaranteed share (MEMORY_LOW), or None."""
    try:
        return parse_size(lim.get("MEMORY_LOW") or "") or None
    except ValueError:
        return None


# ---------- sizes ----------

_UNITS = {"K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


def parse_size(s):
    s = str(s).strip().upper()
    if s in ("INFINITY", "MAX", ""):
        return None
    if s[-1] in _UNITS:
        return int(float(s[:-1]) * _UNITS[s[-1]])
    return int(s)


def human(n):
    if n is None:
        return "∞"
    n = float(n)
    for u in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024 or u == "T":
            return f"{n:.0f}{u}" if u == "B" else f"{n:.1f}{u}"
        n /= 1024


def size_text(n):
    """Bytes for people: "9.6 GB", "600 MB", "0 GB". Same unit names everywhere people read numbers (the dashboard,
    `box status`), never the "9.6G" shorthand."""
    if n is None:
        return "no limit"
    n = float(n)
    if abs(n) < 1 << 20:
        return "0 MB" if n < 512 << 10 else "1 MB"
    n /= 1024
    for u in ("MB", "GB", "TB"):
        n /= 1024
        if abs(n) < 1000 or u == "TB":
            if n >= 100 or u == "MB":
                return f"{n:.0f} {u}"
            return f"{n:.1f} {u}".replace(".0 ", " ")
    return f"{n:.1f} TB"


def disk_usage_text(row, formatter=size_text):
    """Format an account reading without turning a failed count into zero or a current estimate."""
    if row.get("disk") is None:
        return "unknown"
    return formatter(row["disk"]) + (" (last known)" if row.get("disk_stale") else "")


# The words people see, one meaning each (docs/glossary.md is generated from this; the dashboard's Home tab and
# `box help words` show it too). Change a word here and in the UI together.
GLOSSARY = (
    ("Machine", "A computer treehouse runs on, called by its name (for example {machine}). Each machine has its own "
                "memory and disk, and your files stay on the machine where they were made."),
    ("Dashboard", "This website. Its tabs are Home, Messages, History, Servers, Machines and Account."),
    ("T3", "The chat app where you talk to your AI agent. Open it in this browser with Open T3, or use the T3 app on "
           "your phone or laptop (it's called T3 Code in the app stores)."),
    ("AI account", "Your own Claude, ChatGPT or Google subscription. Agents use it to think. You need only one, and "
                   "that company bills you for it, not treehouse."),
    ("Agent", "An AI coding assistant (Claude Code, Codex, or Google's Antigravity, which uses Gemini) that works on "
              "the machine for you. An agent session is one chat with it."),
    ("Server", "An app, site or bot of yours that keeps running on the machine, with its own link."),
    ("Group server", "A server the whole group shares. Anyone in the group can start, stop or change it."),
    ("Database or container", "A program your agent started with Docker, such as a Postgres or Supabase database. It "
                              "keeps running until someone stops it."),
    ("Friend", "Someone with an account on the machine. The owner runs the machines and invites friends."),
    ("Request", "Something an agent asks the owner for: a program to install for everyone, or a setting to change."),
    ("Archive", "Where a project nobody opened for a while goes, once all its work is saved on GitHub. You can bring "
                "it back from your Account tab."),
    ("Successor", "The rule that moves the main role to another machine automatically if the main machine stops "
                  "answering. Off by default; copies of your chats are a separate setting."),
    ("Subscription", "One AI sign-in with its own usage allowance (for example Claude 1 or ChatGPT 1). The router "
                     "spreads new agent sessions across your subscriptions."),
)


def printable(s):
    """Friend-controlled text for an admin's terminal: no escape sequences or other controls."""
    return "".join(c if c.isprintable() else "?" for c in str(s))


# ---------- agent-reported issues (each user's ~/.sharedbox/issues.jsonl) ----------

ISSUES_REL = os.path.join(".sharedbox", "issues.jsonl")
ISSUE_KINDS = ("slow", "broken", "missing", "limit", "confusing", "other")


def read_issues(since=0, users=None, limit=1 << 20):
    """Every user's agent-reported issues newer than `since`, oldest first.

    Runs as root over files users control: O_NOFOLLOW + owner/regular-file checks on the opened fd,
    only the last `limit` bytes, and malformed lines are skipped. Text is NOT sanitized here; use
    printable()/html.escape when showing it.
    """
    import stat as _stat
    out = []
    for pw in pwd.getpwall():
        if pw.pw_uid < 1000 or pw.pw_uid >= 65534 or (users and pw.pw_name not in users):
            continue
        path = os.path.join(pw.pw_dir, ISSUES_REL)
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            continue
        with os.fdopen(fd, "rb") as f:
            st = os.fstat(fd)
            if not _stat.S_ISREG(st.st_mode) or st.st_uid != pw.pw_uid or st.st_nlink != 1:
                continue
            if st.st_size > limit:
                f.seek(st.st_size - limit)
                f.readline()  # drop the partial first line
            data = f.read(limit).decode(errors="replace")
        for line in data.splitlines():
            try:
                r = json.loads(line)
                ts = r["ts"] = int(float(r.get("ts", 0)))
            except (ValueError, TypeError, AttributeError, OverflowError):
                continue
            if since <= ts <= time.time() + 3600 and isinstance(r.get("text"), str):
                r["user"] = pw.pw_name  # the file's owner, not whatever the line claims
                r["kind"] = r.get("kind") if r.get("kind") in ISSUE_KINDS else "other"
                out.append(r)
    out.sort(key=lambda r: r["ts"])
    return out


def group_issues(issues):
    """Collapse repeats: [(count, users, first_ts, last_ts, sample)] most-reported first."""
    groups = {}
    for r in issues:
        key = (r["kind"], re.sub(r"\W+", " ", r["text"].lower()).strip()[:80])
        g = groups.setdefault(key, {"n": 0, "users": set(), "first": r["ts"], "last": r["ts"], "r": r})
        g["n"] += 1
        g["users"].add(r["user"])
        g["last"], g["r"] = r["ts"], r
    return sorted(((g["n"], sorted(g["users"]), g["first"], g["last"], g["r"]) for g in groups.values()),
                  key=lambda x: (-len(x[1]), -x[0], -x[3]))


# ---------- cgroup / system reads (world-readable) ----------

def slice_path(uid):
    return os.path.join(CGROUP_ROOT, "user.slice", f"user-{uid}.slice")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def read_cgroup(path):
    """Snapshot of one cgroup: cpu usec, memory, pids, throttling, limits."""
    if not os.path.isdir(path):
        return None
    stat = {}
    for line in (_read(os.path.join(path, "cpu.stat")) or "").splitlines():
        k, _, v = line.partition(" ")
        stat[k] = int(v)

    def num(name):
        v = _read(os.path.join(path, name))
        if v is None or v == "max":
            return None
        try:
            return int(v.split()[0])
        except ValueError:
            return None

    cpu_max = (_read(os.path.join(path, "cpu.max")) or "max").split()
    split = sbrunning.mem_split(path)
    quota = None
    if cpu_max and cpu_max[0] != "max":
        quota = int(cpu_max[0]) / int(cpu_max[1])
    return {
        "t": time.monotonic(),
        "cpu_usec": stat.get("usage_usec", 0),
        "throttled_usec": stat.get("throttled_usec", 0),
        "mem": num("memory.current") or 0,  # includes reclaimable cache: show mem_used to people
        "mem_used": split[0] if split else None,
        "mem_cache": split[1] if split else None,
        "mem_high": num("memory.high"),
        "mem_max": num("memory.max"),
        "swap": num("memory.swap.current") or 0,
        "pids": num("pids.current") or 0,
        "pids_max": num("pids.max"),
        "cpu_quota_cores": quota,
    }


def read_psi(kind, *, include_recent=False):
    """Read avg60 from /proc/pressure/<kind>. Include recent stalls by taking the larger of avg10 and avg60."""
    out = {}
    for line in (_read(f"/proc/pressure/{kind}") or "").splitlines():
        parts = line.split()
        if not parts:
            continue
        vals = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
        for window in (("avg60", "avg10") if include_recent else ("avg60",)):
            try:
                value = float(vals.get(window, 0))
            except ValueError:
                continue
            if 0 <= value <= 100:
                out[parts[0]] = max(out.get(parts[0], 0), value)
    return out


def meminfo():
    m = {}
    for line in (_read("/proc/meminfo") or "").splitlines():
        k, _, v = line.partition(":")
        m[k] = int(v.split()[0]) * 1024
    return m


def disk_free(path="/home"):
    st = os.statvfs(path)
    total = st.f_blocks * st.f_frsize
    free = st.f_bavail * st.f_frsize
    return total, free


def disk_low(cfg, total=None, free=None):
    """Less than DISK_LOW_FREE_PCT of the disk is free (measured now unless given)."""
    if total is None:
        total, free = disk_free()
    return 100 * free / total < float(cfg.get("DISK_LOW_FREE_PCT") or DEFAULTS["DISK_LOW_FREE_PCT"])


# % of the last minute some program waited for it: from here on a machine is "moderate", and from here on "busy"
# (the disk alone never makes it "busy": the kernel also counts background jobs that only use the disk while nobody else
# does, so half a minute of waiting there can be a clean-up or a test VM that slows nobody down)
PRESSURE = {"psi_cpu": (25, 60), "psi_mem": (5, 20), "psi_io": (15, 100)}


def box_load():
    """Box-wide pressure summary used by `box status` and the dashboard."""
    total, free = disk_free()
    mi = meminfo()
    la = (_read("/proc/loadavg") or "0 0 0").split()[:3]
    cpu = read_psi("cpu").get("some", 0.0)
    mem = read_psi("memory").get("some", 0.0)
    waits = read_psi("io")
    io = waits.get("some", 0.0)
    now = {"psi_cpu": cpu, "psi_mem": mem, "psi_io": io}
    over = max(sum(now[k] > lim for lim in PRESSURE[k]) for k in now)
    level = ("calm", "moderate", "busy")[over]
    return {
        "level": level,
        "ncpu": os.cpu_count(),
        "loadavg": [float(x) for x in la],
        **now, "psi_io_full": waits.get("full", 0.0),
        "mem_total": mi.get("MemTotal", 0),
        "mem_avail": mi.get("MemAvailable", 0),
        "disk_total": total, "disk_free": free,
    }


# ---------- reboots ----------

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def reboot_days(cfg):
    """SCHEDULED_REBOOT_DAYS as ['Wed', 'Sun'] (config order, bad entries dropped)."""
    out = []
    for d in (cfg.get("SCHEDULED_REBOOT_DAYS") or "").split(","):
        d = d.strip()[:3].title()
        if d in WEEKDAYS and d not in out:
            out.append(d)
    return out


def _and(items):
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def reboot_schedule_text(cfg):
    """'twice a week (Wed and Sun at 04:00)', or "" when there are no scheduled reboots."""
    days, t = reboot_days(cfg), cfg.get("REBOOT_TIME") or "04:00"
    if not days:
        return ""
    if len(days) == 7:
        return f"every day at {t}"
    times = {1: "once a week", 2: "twice a week", 3: "three times a week"}.get(len(days), f"{len(days)} times a week")
    return f"{times} ({_and(days)} at {t})"


def reboot_hold_until(cfg, now=None):
    """Epoch when a temporary reboot hold ends, or None when inactive (unset, malformed or past)."""
    until = parse_local_time(cfg.get("REBOOT_HOLD_UNTIL"))
    return until if until and (now or time.time()) < until else None


def reboot_hold_reconcile(cfg, now=None):
    """Record when a REBOOT_HOLD_UNTIL hold starts and ends.
    Returns "on"/"off" when state changed, else None. Called by sharedbox-admin and janitor tick."""
    until = reboot_hold_until(cfg, now)
    active = bool(until)
    st = read_json(REBOOT_HOLD_STATE, {}) or {}
    if bool(st.get("active")) == active:
        return None
    until_s = cfg.get("REBOOT_HOLD_UNTIL", "").strip() if active else ""
    write_json(REBOOT_HOLD_STATE, {"active": active, "ts": int(time.time()), "until": until_s}, mode=0o644)
    log_event("reboot_hold_on" if active else "reboot_hold_off", None, until=until_s)
    return "on" if active else "off"


def next_scheduled_reboot(cfg, now=None):
    """Epoch seconds of the next SCHEDULED_REBOOT_DAYS reboot, or None."""
    days = reboot_days(cfg)
    try:
        hh, mm = (int(x) for x in (cfg.get("REBOOT_TIME") or "04:00").split(":")[:2])
    except ValueError:
        return None
    now = now or time.time()
    hold = reboot_hold_until(cfg, now)
    after = max(now, hold) if hold else now
    for i in range(8):
        t = time.localtime(after + i * 86400)
        if WEEKDAYS[t.tm_wday] not in days:
            continue
        ts = time.mktime((t.tm_year, t.tm_mon, t.tm_mday, hh, mm, 0, 0, 0, -1))
        if ts > after:
            return ts
    return None


def pending_shutdown():
    """Epoch seconds of a pending `shutdown -r` (security updates, or the scheduled one), or None."""
    try:
        with open("/run/systemd/shutdown/scheduled") as f:
            kv = dict(l.strip().split("=", 1) for l in f if "=" in l)
        if kv.get("MODE", "reboot") == "reboot" and kv.get("USEC"):
            return int(kv["USEC"]) / 1e6
    except (OSError, ValueError):
        pass
    return None


def reboot_info(cfg, now=None):
    """What to tell people about the next reboot: {at, why ('updates'|'scheduled'), postponed, latest, schedule,
    hold_until}. `at` None = nothing planned. A scheduled reboot that is waiting for agents to finish their turn
    has postponed=True and `latest` = when it happens regardless."""
    now = now or time.time()
    out = {"at": None, "why": None, "postponed": False, "latest": None, "schedule": reboot_schedule_text(cfg),
           "hold_until": reboot_hold_until(cfg, now)}
    st = read_json(REBOOT_STATE, {}) or {}
    pend = pending_shutdown()
    if pend and pend > now - 600:
        out.update(at=pend, why="scheduled" if st.get("state") == "rebooting" else "updates")
        return out
    try:
        latest = float(st.get("deadline") or 0)
    except (TypeError, ValueError):
        latest = 0
    if st.get("state") == "waiting" and latest > now:
        out.update(at=now, why="scheduled", postponed=True, latest=latest)
        return out
    nxt = next_scheduled_reboot(cfg, now)
    if nxt:
        out.update(at=nxt, why="scheduled")
    return out


# ---------- coding-agent processes ----------

_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


def agent_processes(uids=None, pids=None):
    """{pid: (uid, agent, cpu_ticks)} for coding-agent processes (every agent lib/sbagents.py knows: Claude, Codex,
    OpenCode, Antigravity, Gemini, ...), optionally only `uids` / `pids`. Reads /proc only; other users' entries are
    visible to root (and to themselves)."""
    import sbagents
    out = {}
    for pid in (pids if pids is not None else os.listdir("/proc")):
        pid = str(pid)
        if not pid.isdigit():
            continue
        try:
            uid = os.stat(f"/proc/{pid}").st_uid
            if uids is not None and uid not in uids:
                continue
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                argv = f.read(4096).split(b"\0")[:2]
            with open(f"/proc/{pid}/stat") as f:
                raw = f.read()
            comm = raw[raw.index("(") + 1:raw.rindex(")")]
            stat_f = raw.rsplit(")", 1)[1].split()
        except (OSError, ValueError):
            continue
        agent = sbagents.which(comm, argv)
        if agent:
            out[int(pid)] = (uid, agent, int(stat_f[11]) + int(stat_f[12]))
    return out


def agent_sessions(proc="/proc", agents=None):
    """How many agent sessions run here, every account's. One session is often two processes with an agent's name (a
    launcher script and the program it starts), and Claude Code's own search tools run from its binary: neither is
    another session. An agent started by an agent's shell is."""
    a, n = agent_processes() if agents is None else agents, 0
    for pid in a:
        try:
            with open(f"{proc}/{pid}/stat") as f:
                parent = int(f.read().rsplit(")", 1)[1].split()[1])
            with open(f"{proc}/{pid}/cmdline", "rb") as f:
                name = os.path.basename(f.read(4096).split(b"\0")[0])
        except (OSError, ValueError, IndexError):
            continue
        n += parent not in a and name not in (b"ugrep", b"rg", b"bfs")
    return n


def _tree_ticks(root_pids):
    """CPU ticks of each root pid plus all its descendants (builds, tests, dev servers it started)."""
    kids, ticks = {}, {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open(f"/proc/{pid}/stat") as f:
                st = f.read().rsplit(")", 1)[1].split()
        except OSError:
            continue
        kids.setdefault(int(st[1]), []).append(int(pid))
        ticks[int(pid)] = int(st[11]) + int(st[12])
    out = {}
    for r in root_pids:
        total, todo, seen = 0, [r], set()
        while todo:
            p = todo.pop()
            if p in seen:
                continue
            seen.add(p)
            total += ticks.get(p, 0)
            todo += kids.get(p, [])
        out[r] = total
    return out


def process_table():
    """{pid: (parent, name, CPU ticks used)}"""
    out = {}
    for pid in filter(str.isdigit, os.listdir("/proc")):
        try:
            with open(f"/proc/{pid}/stat") as f:
                raw = f.read()
        except OSError:
            continue
        st = raw.rsplit(")", 1)[1].split()
        out[int(pid)] = (int(st[1]), raw[raw.index("(") + 1:raw.rindex(")")], int(st[11]) + int(st[12]))
    return out


def tree_of(root, procs):
    """A process and everything it started, from process_table()."""
    kids = {}
    for p, v in procs.items():
        kids.setdefault(v[0], []).append(p)
    out, todo = [], [root]
    while todo:
        p = todo.pop()
        if p in procs and p not in out:
            out.append(p)
            todo += kids.get(p, [])
    return out


SHELLS = {"bash", "sh", "zsh", "fish", "dash"}


def program_of(root, procs):
    """What a command (a shell, usually) runs right now, by name: the newest program below it that isn't a shell."""
    names = [procs[p][1] for p in sorted(tree_of(root, procs)) if procs[p][1] not in SHELLS]
    return printable(names[-1] if names else procs[root][1] if root in procs else "")[:40]


def argv_of(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return [a.decode(errors="replace") for a in f.read(4096).split(b"\0")[:-1]]
    except OSError:
        return []


def session_age(pid):
    """(the session a process belongs to, seconds since it started), (0, 0) when it's gone."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            st = f.read().rsplit(")", 1)[1].split()
        with open("/proc/uptime") as f:
            return int(st[3]), max(0, float(f.read().split()[0]) - int(st[19]) / _CLK_TCK)
    except (OSError, ValueError, IndexError):
        return 0, 0


def busiest_program(root, seconds=2.0):
    """The name of the program using the most CPU among an agent process and everything it started ('' if none)."""
    before = process_table()
    time.sleep(seconds)
    now = process_table()
    used = {p: now[p][2] - before[p][2] if p in before else now[p][2] for p in tree_of(root, now)}
    top = max(used, key=used.get, default=None)
    return printable(now[top][1])[:40] if top and used[top] > 0 else ""


def busy_agents(uids=None, pids=None, seconds=3.0, min_cpu_pct=1.0):
    """{pid: (uid, agent)} of agent processes that, with everything they started, used CPU during a short sample:
    an agent mid-turn (streaming, running a build or tests). One waiting for its user's next message uses ~none."""
    a = agent_processes(uids, pids)
    if not a:
        return {}
    t0 = _tree_ticks(list(a))
    time.sleep(seconds)
    t1 = _tree_ticks(list(a))
    need = min_cpu_pct / 100 * seconds * _CLK_TCK
    return {p: (v[0], v[1]) for p, v in a.items() if p in t1 and t1[p] - t0.get(p, 0) >= need}


# ---------- tailscale ----------

def tailscale_ip4():
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                             text=True, timeout=5).stdout.split()
        return out[0] if out else None
    except (OSError, subprocess.TimeoutExpired):
        return None


BOX_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
BOX_IP_RE = re.compile(r"100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])"
                       r"\.(25[0-5]|2[0-4][0-9]|1?[0-9]?[0-9])")  # an IPv4 in Tailscale's 100.64.0.0/10


def boxes(cfg):
    """BOXES as an ordered {name: ip}. Entries are "name=ip" split on spaces/commas; a bad entry or a repeated
    name or ip is dropped. This machine is in the list too (the same line goes on every machine). Never raises."""
    out = {}
    for item in re.split(r"[\s,]+", str(cfg.get("BOXES") or "")):
        name, _, ip = item.partition("=")
        name = name.strip().lower()
        if BOX_NAME_RE.fullmatch(name) and BOX_IP_RE.fullmatch(ip) and name not in out and ip not in out.values():
            out[name] = ip
    return out


def tailscale_status():
    """`tailscale status --json` (peers included) as a dict, or None. Read-only; works without root."""
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True, timeout=5)
        d = json.loads(r.stdout) if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return d if isinstance(d, dict) else None


def t3_https_port(port):
    """The https port Tailscale serves an account's T3 on (`tailscale serve`, janitor tick): the owner T3's 3773 ->
    13773, a friend's 20000+ block -> 40000+ (clear of every friend block). The T3 app and T3's links between
    machines refuse plain http to a bare 100.x address, and a browser on an https page can't fetch http at all."""
    return port + 10000 if port < 10000 else port + 20000


def ts_dns_name(status=None):
    """This machine's Tailscale MagicDNS name (<host>.<tailnet>.ts.net), or ""."""
    st = status if status is not None else tailscale_status()
    return str(((st or {}).get("Self") or {}).get("DNSName") or "").rstrip(".")


def ts_https_name(status=None):
    """This machine's MagicDNS name when the tailnet can issue it an https certificate (HTTPS on in the admin
    console), else "". `status` is `tailscale status --json` (read when omitted)."""
    st = status if status is not None else tailscale_status()
    name = ts_dns_name(st)
    return name if name and name in ((st or {}).get("CertDomains") or ()) else ""


def tailscale_serve_status():
    """`tailscale serve status --json` as a dict ({} when nothing is served, None when it can't be read)."""
    try:
        r = subprocess.run(["tailscale", "serve", "status", "--json"], capture_output=True, text=True, timeout=10)
        d = json.loads(r.stdout or "{}") if r.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None
    return d if isinstance(d, dict) else None


def t3_https_origin(port, status=None, serve=None):
    """https://<name>.ts.net:<https port> when Tailscale serves this T3 port over https now, else ""."""
    name = ts_https_name(status)
    serve = serve if serve is not None else tailscale_serve_status()
    if not name or not serve:
        return ""
    hp = t3_https_port(port)
    h = (((serve.get("Web") or {}).get(f"{name}:{hp}") or {}).get("Handlers") or {}).get("/") or {}
    return f"https://{name}:{hp}" if str(h.get("Proxy") or "").endswith(f":{port}") else ""


def tailscale_whois(ip):
    """Return {'login','id','node'} for a tailnet peer IP, or None."""
    try:
        r = subprocess.run(["tailscale", "whois", "--json", ip], capture_output=True,
                           text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    try:
        d = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None
    up = d.get("UserProfile") or {}
    node = d.get("Node") or {}
    if not up.get("LoginName") or not up.get("ID"):
        return None
    return {"login": up["LoginName"], "id": str(up["ID"]),
            "display": up.get("DisplayName") or up["LoginName"],
            "node": (node.get("Name") or "").rstrip(".")}


def person_whois(cfg, ip):
    """tailscale_whois for an address that stands for one person, else None. A treehouse machine (this one, or one in
    BOXES) doesn't: everyone with an account there sends from its address, and Tailscale names the machine's owner."""
    if ip in ("127.0.0.1", "::1") or ip == tailscale_ip4() or ip in boxes(cfg).values():
        return None
    return tailscale_whois(ip)


# ---------- public front door (sharedbox-gate) ----------

TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{43}")  # secrets.token_urlsafe(32)
HOOK_PATH = "/_hook/github"  # GitHub's push messages (skills repos): the gate's one path without an Access token
LEGACY_SESSION_COOKIE = "__Host-sbgate"  # stripped at the proxy boundary; never authenticates requests


def public_url(cfg):
    """PUBLIC_URL without a trailing slash, or "" if the gateway is off (or misconfigured)."""
    if (cfg.get("PUBLIC_MODE") or "").strip().lower() != "cloudflare":
        return ""
    u = (cfg.get("PUBLIC_URL") or "").strip().rstrip("/")
    return u if re.fullmatch(r"https://[A-Za-z0-9.-]+(:[0-9]{1,5})?", u) else ""


def public_mode(cfg):
    """Cloudflare is the only public mode; otherwise public access is disabled."""
    return "cloudflare" if public_url(cfg) else ""


def ssh_host(cfg):
    """The hostname friends' laptops SSH to through Cloudflare, or "" when that isn't turned on."""
    h = (cfg.get("SSH_HOST") or "").strip().lower()
    if public_mode(cfg) != "cloudflare" or not cfg.get("CF_SSH_APP_ID") or h == "off":
        return ""
    return h if re.fullmatch(r"([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", h) else ""


def owner_emails(cfg):
    return sorted({e.strip().lower() for e in (cfg.get("CF_OWNER_EMAILS") or "").split(",") if e.strip()})


def owner_account(cfg):
    """The owner account (OWNER_T3_USER, default the first ADMIN_USERS) as a pwd entry, else None.
    CF_OWNER_EMAILS act as this account on the public site (their T3 Code and their /_box/me page)."""
    name = (cfg.get("OWNER_T3_USER") or "").strip() or next(iter(admin_users(cfg)), "")
    try:
        return pwd.getpwnam(name) if name else None
    except KeyError:
        return None


def user_by_email(email, users=None):
    """(name, record) of the one active friend whose registry email is `email` (case-insensitive).
    Two accounts claiming one email is ambiguous: nobody gets in with it."""
    if not isinstance(email, str) or not email:
        return None, None
    email = email.strip().lower()
    users = friend_users() if users is None else users
    hits = [(n, r) for n, r in users.items() if str(r.get("email") or "").strip().lower() == email]
    if len(hits) != 1 or hits[0][1].get("status", "active") != "active":
        return None, None
    return hits[0]


def email_taken(email, reg=None):
    """Name of any account (active or not) already using `email`, else None."""
    email = (email or "").strip().lower()
    for n, r in (reg or registry()).get("users", {}).items():
        if email and str(r.get("email") or "").strip().lower() == email:
            return n
    return None


CONF_VALUE_RE = re.compile(r"[A-Za-z0-9 ._:/@,+%=-]*")


# ---------- what reaches the owner, and when (NOTIFY) ----------
DIGEST = os.path.join(STATE_DIR, "digest.jsonl")
# Needs a person now: hardware failing, the disk filling up, a security hole being exploited, money, a machine
# that couldn't fix itself. Everything treehouse recovers from by itself (a restart, a rolled-back update, a
# service it restarted, an install for one account) is routine.
EMERGENCY_RE = re.compile(
    r"disk almost full|filesystem errors|SMART health|exploited right now|Cloudflare usage|"
    r"no backup for over \d+ hours|test restore of the backups|"
    r"didn't come back|couldn't recover|can't recover|is unreachable|data loss|needs a person", re.I)


def problem_agent(cfg):
    """Problems go to an agent thread instead of messages (lib/sbproblems.py)."""
    return str(cfg.get("PROBLEM_AGENT") or "").strip().lower() in ("1", "on", "yes", "true")


def quiet(cfg):
    return problem_agent(cfg) or (cfg.get("NOTIFY") or "all").strip().lower() == "quiet"


def notify_now(cfg, subject, text="", kind="routine", now=None):
    """Should a message to the owner go out now? kind: "emergency" and "decision" always do; "routine" does unless
    NOTIFY=quiet, which puts it in the daily digest instead (returns False)."""
    if not quiet(cfg) or kind in ("emergency", "decision") or EMERGENCY_RE.search(subject or ""):
        return True
    try:
        with open(DIGEST, "a") as f:
            f.write(json.dumps({"ts": int(now or time.time()), "subject": str(subject)[:300],
                                "text": str(text)[:3000]}) + "\n")
        os.chmod(DIGEST, 0o600)
    except OSError:
        return True   # couldn't keep it for later: better said now than lost
    return False


def take_digest(now=None):
    """The digest's entries, and an empty digest. [] when there's nothing."""
    try:
        with open(DIGEST) as f:
            items = [json.loads(ln) for ln in f if ln.strip()]
    except (OSError, ValueError):
        return []
    try:
        os.unlink(DIGEST)
    except OSError:
        pass
    return items


# NixOS: settings fixed by the system configuration (services.treehouse.settings). install.sh --state-only copies
# them into a marked block at the end of sharedbox.conf, so every reader sees them and they win (the last line of
# a key wins); set_config refuses to change them. docs/nixos.md section 5.
NIX_SETTINGS = os.environ.get("TREEHOUSE_NIX_SETTINGS", "/etc/treehouse/settings.conf")
NIX_BLOCK_START = "# ---- set by the NixOS configuration (services.treehouse.settings); change them there ----"
NIX_BLOCK_END = "# ---- end of the NixOS settings ----"


class LockedSetting(ValueError):
    """A setting the machine's NixOS configuration fixes."""


def nix_settings(path=None):
    """KEY -> value of the settings the NixOS configuration fixes ({} elsewhere)."""
    out = {}
    try:
        with open(path or NIX_SETTINGS) as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def write_nix_block(path=None, settings_path=None):
    """Rewrite the NixOS block at the end of sharedbox.conf from the settings file (removed when empty)."""
    path = path or CONF_PATH
    d, base = os.path.split(path)
    with file_lock(os.path.join(d, "." + base + ".lock"), wait=120):   # the same lock as set_config
        _write_nix_block(path, nix_settings(settings_path))


def _write_nix_block(path, fixed):
    try:
        with open(path) as f:
            lines = f.read().splitlines()
        st = os.stat(path)
        mode, owner = st.st_mode & 0o7777, (st.st_uid, st.st_gid)
    except FileNotFoundError:
        lines, mode, owner = [], 0o644, None
    out, inside = [], False
    for line in lines:
        if line == NIX_BLOCK_START:
            inside = True
        elif line == NIX_BLOCK_END:
            inside = False
        elif not inside:
            out.append(line)
    while out and out[-1] == "":
        out.pop()
    if fixed:
        out += ["", NIX_BLOCK_START] + [f"{k}={v}" for k, v in fixed.items()] + [NIX_BLOCK_END]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".tmp-conf-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(out) + "\n")
        os.chmod(tmp, mode)
        if owner and os.geteuid() == 0:
            os.chown(tmp, *owner)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def owner_site_t3(cfg):
    """(port, home) of the T3 the public site opens for the owner: what OWNER_SITE_T3 names, else (OWNER_T3_PORT, None). (None, None)
    when the owner T3 isn't on this machine's site. Who makes a sign-in for it checks the folder's owner (sbadminportal.py)."""
    own = str(cfg.get("OWNER_T3_PORT") or "").strip()
    if not own.isdigit():
        return None, None
    m = re.fullmatch(r"(\d{2,5}) +(/\S+)", str(cfg.get("OWNER_SITE_T3") or "").strip())
    if m and int(m[1]) < 65536:
        return int(m[1]), m[2].rstrip("/")
    return int(own), None


def set_config(updates, path=None):
    """Set KEY=VALUE lines in sharedbox.conf in place: comments, order and other keys are kept. The first
    KEY= line is rewritten (later duplicates dropped, since the last one would win); new keys are appended.
    Atomic, and the file keeps its mode and owner. One writer at a time (a 0600 lock file next to it): the admin
    daemon, fed-sync and a hand-over's jobs all write it, and a lost write could leave two main machines or none.
    Keys the NixOS configuration fixes are refused."""
    path = path or CONF_PATH
    locked = sorted(k for k in updates if k in nix_settings())
    if locked:
        raise LockedSetting(f"{', '.join(locked)} {'is' if len(locked) == 1 else 'are'} set by this machine's "
                            "NixOS configuration (services.treehouse.settings in /etc/nixos/treehouse.nix); "
                            "change it there")
    for k, v in updates.items():
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", k) or not CONF_VALUE_RE.fullmatch(str(v)):
            raise ValueError(f"refusing to write {k}: unexpected characters in the value")
    d, base = os.path.split(path)
    with file_lock(os.path.join(d, "." + base + ".lock"), wait=120):
        _set_config(updates, path)


def _set_config(updates, path):
    try:
        with open(path) as f:
            lines = f.read().splitlines()
        st = os.stat(path)
        mode, owner = st.st_mode & 0o7777, (st.st_uid, st.st_gid)
    except FileNotFoundError:
        lines, mode, owner = [], 0o644, None
    done, out = set(), []
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in updates:
            if key in done:
                continue
            out.append(f"{key}={updates[key]}")
            done.add(key)
        else:
            out.append(line)
    missing = [k for k in updates if k not in done]
    if missing:
        out += ["", "# set by sharedbox-admin"] + [f"{k}={updates[k]}" for k in missing]
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".tmp-conf-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write("\n".join(out) + "\n")
            f.flush()
            os.fchmod(f.fileno(), mode)
            if owner and os.geteuid() == 0:
                os.fchown(f.fileno(), *owner)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def token_hash(tok):
    return hashlib.sha256(tok.encode()).hexdigest()


def gate_path(kind, h):
    assert kind in GATE_KINDS and re.fullmatch(r"[0-9a-f]{64}", h)
    return os.path.join(GATE_DIR, kind, h + ".json")


def gate_lookup(kind, tok):
    """(record, hash) for a live (unexpired) token of `kind`, else (None, hash-or-None).

    Records are stored under sha256(token), never the token itself. The lookup is by hash, so
    timing reveals nothing useful about the secret; the stored hash is still compared in constant time.
    """
    if not isinstance(tok, str) or not TOKEN_RE.fullmatch(tok):
        return None, None
    h = token_hash(tok)
    rec = read_json(gate_path(kind, h))
    if not isinstance(rec, dict) or not hmac.compare_digest(str(rec.get("hash", "")), h):
        return None, h
    try:
        if float(rec.get("expires", 0)) < time.time():
            return None, h
    except (TypeError, ValueError):
        return None, h
    return rec, h


def gate_records(kind):
    """[(hash, record)] for every stored record of `kind`, expired ones included."""
    out = []
    try:
        names = os.listdir(os.path.join(GATE_DIR, kind))
    except OSError:
        return out
    for n in names:
        h = n[:-5]
        if n.endswith(".json") and re.fullmatch(r"[0-9a-f]{64}", h):
            rec = read_json(os.path.join(GATE_DIR, kind, n))
            if isinstance(rec, dict):
                out.append((h, rec))
    return out


def active_friend(name, users=None):
    """The registry record of an existing, active friend account, else None."""
    users = friend_users() if users is None else users
    rec = users.get(name) if isinstance(name, str) else None
    return rec if rec and rec.get("status", "active") == "active" else None


# ---------- validation ----------

USERNAME_RE = re.compile(r"^[a-z][a-z0-9]{2,15}$")
RESERVED = {"root", "admin", "sharedbox", "friends", "daemon", "bin", "sys", "sync",
            "games", "man", "mail", "news", "uucp", "proxy", "backup", "list", "irc",
            "nobody", "systemd", "syslog", "ubuntu", "ssh", "sshd", "docker", "www",
            "sudo", "adm", "staff", "users", "test", "guest", "operator"}
KEY_TYPES = ("ssh-ed25519", "sk-ssh-ed25519@openssh.com", "ecdsa-sha2-nistp256",
             "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
             "sk-ecdsa-sha2-nistp256@openssh.com", "ssh-rsa")


def validate_username(name, cfg):
    if not USERNAME_RE.match(name or ""):
        return "username must be 3-16 chars: lowercase letters/digits, starting with a letter"
    if name in RESERVED or name in admin_users(cfg):
        return "that username is reserved"
    try:
        pwd.getpwnam(name)
        return "that username is taken"
    except KeyError:
        pass
    try:
        grp.getgrnam(name)
        return "that username is taken"
    except KeyError:
        pass
    return None


EMAIL_RE = re.compile(r"[^@\s]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")


def validate_email(email):
    """Optional contact email (security alerts). Returns (normalized, error)."""
    email = (email or "").strip()
    if not email:
        return "", None
    if len(email) > 254 or not EMAIL_RE.fullmatch(email) or not email.isprintable():
        return None, "that email address doesn't look right (or leave it empty)"
    return email, None


def validate_pubkey(key):
    """Returns (normalized_key, error). Only plain single-line public keys, no options."""
    key = (key or "").strip()
    if not key or "\n" in key or "\r" in key or len(key) > 4096:
        return None, "paste exactly one public key line (e.g. the contents of ~/.ssh/id_ed25519.pub)"
    parts = key.split()
    if len(parts) < 2 or parts[0] not in KEY_TYPES:
        return None, "that doesn't look like an SSH public key (expected ssh-ed25519 AAAA...)"
    if not re.fullmatch(r"[A-Za-z0-9+/=]+", parts[1]):
        return None, "malformed key data"
    comment = re.sub(r"[^A-Za-z0-9@._+-]", "", " ".join(parts[2:]))[:64]
    norm = f"{parts[0]} {parts[1]}" + (f" {comment}" if comment else "")
    with tempfile.NamedTemporaryFile("w", suffix=".pub") as f:
        f.write(norm + "\n")
        f.flush()
        r = subprocess.run(["ssh-keygen", "-l", "-f", f.name], capture_output=True, text=True)
    if r.returncode != 0:
        return None, "ssh-keygen rejected that key"
    bits = int(r.stdout.split()[0])
    if parts[0] == "ssh-rsa" and bits < 3072:
        return None, "RSA keys must be at least 3072 bits (ed25519 recommended)"
    return norm, None


# ---------- equal limits for every account, the owner account included ----------

def limited_accounts(cfg):
    """{name: (uid, registry record or None)}: every friend plus the owner accounts (ADMIN_USERS,
    OWNER_T3_USER). All of them get the same slice limits."""
    out = {n: (r["uid"], r) for n, r in friend_users().items()}
    names = set(admin_users(cfg))
    owner = owner_account(cfg)
    if owner:
        names.add(owner.pw_name)
    for n in names - set(out):
        try:
            out[n] = (pwd.getpwnam(n).pw_uid, None)
        except KeyError:
            pass
    return out


# ---------- emergency memory boost (`box boost`, the dashboard's Boost button) ----------
# Root raises one account's slice to BOOST_MEMORY for BOOST_HOURS with `systemctl set-property --runtime`
# (a /run drop-in: gone after a reboot). BOOSTS records it (0644, the dashboard reads it):
#   {"<user>": {"until": epoch, "since": epoch, "memory": "28G", "why": "..."}}
# The janitor's tick (every 10 min, also 1 min after boot) ends expired boosts and re-applies live ones a
# reboot dropped. Nobody needs to approve one; refused only when the box hasn't got the memory free.

BOOSTS = os.path.join(STATE_DIR, "boosts.json")
RUNTIME_CONTROL = "/run/systemd/system.control"


def boosts(now=None):
    """{user: until} for boosts still running (what the dashboard shows)."""
    now = now or time.time()
    st = read_json(BOOSTS, {}) or {}
    return {n: int(r["until"]) for n, r in st.items()
            if isinstance(r, dict) and isinstance(r.get("until"), (int, float)) and r["until"] > now}


def _mem_available():
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) * 1024
    return 0


def _slice_mem_current(uid):
    try:
        with open(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/memory.current") as f:
            return int(f.read())
    except (OSError, ValueError):
        return 0


def _boost_props(cfg, rec):
    """Memory limits are dynamic now (MemoryHigh=infinity, MemoryMax=auto), so a boost (root only, rarely needed)
    just raises the hard cap; an account with an old explicit soft limit keeps the same gap above it."""
    lim = user_limits(cfg, rec)
    cur_max = parse_size(lim["MEMORY_MAX"]) if lim.get("MEMORY_MAX") else None
    if cur_max is None:  # already unlimited: a boost must not add a cap
        return None, [f"MemoryHigh={lim.get('MEMORY_HIGH') or 'infinity'}", "MemoryMax=infinity"]
    high = max(parse_size(cfg["BOOST_MEMORY"]), cur_max)  # never lowers the cap
    soft = parse_size(lim["MEMORY_HIGH"]) if lim.get("MEMORY_HIGH") else None
    if soft is None:
        return high, ["MemoryHigh=infinity", f"MemoryMax={high}"]
    gap = max(0, (parse_size(lim["MEMORY_MAX"]) or soft) - soft)
    return high, [f"MemoryHigh={high}", f"MemoryMax={high + gap}"]


def boost_start(cfg, name, why="", now=None):
    """Root. -> {"ok": bool, "until": epoch, "error": str}"""
    now = int(now or time.time())
    acct = limited_accounts(cfg).get(name)
    if not acct:
        return {"ok": False, "until": 0, "error": f"{name} has no account on this machine"}
    uid, rec = acct
    if rec and rec.get("status", "active") != "active":
        return {"ok": False, "until": 0, "error": "the account is suspended"}
    high, props = _boost_props(cfg, rec)
    if high is None:
        return {"ok": False, "until": 0, "error": f"{name} has no memory cap to raise"}
    st = read_json(BOOSTS, {}) or {}
    cur = st.get(name) if isinstance(st.get(name), dict) else None
    if not (cur and cur.get("until", 0) > now):
        # the extra room the boost allows must actually be free right now
        lim = user_limits(cfg, rec)
        now_cap = parse_size(lim["MEMORY_HIGH"]) or parse_size(lim["MEMORY_MAX"]) or 0
        need = high - max(_slice_mem_current(uid), now_cap)
        avail = _mem_available()
        if need > 0 and avail < need:
            return {"ok": False, "until": 0,
                    "error": f"the machine doesn't have enough free memory for a boost right now ({human(avail)} free, "
                             f"{human(need)} needed). Try again later, or stop something you don't need."}
    until = now + int(float(cfg["BOOST_HOURS"]) * 3600)
    r = subprocess.run(["systemctl", "set-property", "--runtime", f"user-{uid}.slice", *props],
                       capture_output=True, text=True)
    if r.returncode != 0:
        return {"ok": False, "until": 0, "error": "couldn't raise the limit: " + (r.stderr or "")[-200:]}
    st[name] = {"until": until, "since": now, "memory": cfg["BOOST_MEMORY"], "why": str(why or "")[:200]}
    write_json(BOOSTS, st, mode=0o644)
    log_event("boost", name, memory=cfg["BOOST_MEMORY"], until=until, why=str(why or "")[:200])
    return {"ok": True, "until": until, "error": ""}


def boost_end(cfg, name, uid, rec=None):
    """Back to the normal limits. set-property applies them to the running slice right away (removing the drop-in
    alone may leave the live cgroup at the boosted value), then the runtime drop-ins go so /etc rules again."""
    lim = user_limits(cfg, rec)
    subprocess.run(["systemctl", "set-property", "--runtime", f"user-{uid}.slice",
                    f"MemoryHigh={lim['MEMORY_HIGH'] or 'infinity'}", f"MemoryMax={lim['MEMORY_MAX']}"],
                   capture_output=True, check=False)
    d = os.path.join(RUNTIME_CONTROL, f"user-{uid}.slice.d")
    for prop in ("MemoryHigh", "MemoryMax"):
        try:
            os.unlink(os.path.join(d, f"50-{prop}.conf"))
        except FileNotFoundError:
            pass
    subprocess.run(["systemctl", "daemon-reload"], check=False)


def boost_reconcile(cfg, now=None):
    """Root, from the janitor's tick: end expired boosts; re-apply live ones a reboot dropped."""
    now = now or time.time()
    st = read_json(BOOSTS, {}) or {}
    if not st:
        return
    accts = limited_accounts(cfg)
    changed = False
    for name, r in list(st.items()):
        acct = accts.get(name)
        if not acct or not isinstance(r, dict) or not isinstance(r.get("until"), (int, float)):
            st.pop(name)
            changed = True
            continue
        uid, rec = acct
        if r["until"] <= now:
            boost_end(cfg, name, uid, rec)
            st.pop(name)
            changed = True
            log_event("boost_ended", name)
            continue
        high, props = _boost_props(cfg, rec)
        want = props[-1].split("=", 1)[1]  # the MemoryMax the boost set
        try:
            with open(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/memory.max") as f:
                cur = f.read().strip()
        except OSError:
            continue  # nothing running for them right now
        if cur != str(want):
            subprocess.run(["systemctl", "set-property", "--runtime", f"user-{uid}.slice", *props],
                           capture_output=True)
    if changed:
        write_json(BOOSTS, st, mode=0o644)


def migrate_user_state():
    """Root: move request records and account notices out of the retired per-user agent pin store
    (STATE_DIR/agent-pins/<user>/) into USER_STATE/<user>/, then delete the pins. Idempotent."""
    import shutil
    old = os.path.join(STATE_DIR, "agent-pins")
    if not os.path.isdir(old) or os.path.islink(old):
        return
    for user in os.listdir(old):
        src = os.path.join(old, user)
        if os.path.islink(src) or not os.path.isdir(src):
            continue
        dest = os.path.join(USER_STATE, user)
        os.makedirs(dest, mode=0o755, exist_ok=True)
        if os.path.islink(dest):
            continue
        for filename in ("requests.json", "notices.json"):
            path = os.path.join(src, filename)
            if os.path.isfile(path) and not os.path.islink(path) and not os.path.exists(os.path.join(dest, filename)):
                os.replace(path, os.path.join(dest, filename))
    shutil.rmtree(old)


# comm names are cut at 15 characters: "switch-to-confi" is NixOS's switch-to-configuration
PKG_COMMS = {"dpkg", "apt", "apt-get", "aptitude", "unattended-upgr", "pacman", "apt.systemd.dai",
             "nixos-rebuild", "switch-to-confi"}
# The login shell for accounts treehouse creates. On NixOS /bin/bash only exists through envfs, which sshd's
# shell check doesn't accept ("shell /bin/bash does not exist"), so use the system profile's real path there.
NIXOS_BASH = "/run/current-system/sw/bin/bash"


def bash_path():
    return NIXOS_BASH if os.path.exists(NIXOS_BASH) else "/bin/bash"


def _read_text(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


# Package-manager helpers that run all the time and install nothing themselves. unattended-upgrade-shutdown
# (--wait-for-signal, from unattended-upgrades.service) is up from boot to shutdown and its comm is the same
# "unattended-upgr" as the real unattended-upgrade; counting it made every reboot wait its full limit. A real
# install it might start still shows up as dpkg/apt.
PKG_IDLE_HELPERS = {"unattended-upgrade-shutdown"}


def _pkg_idle_helper(proc, pid):
    try:
        with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
            args = f.read().split(b"\0")
    except OSError:
        return False
    return any(os.path.basename(a.decode(errors="replace")) in PKG_IDLE_HELPERS for a in args[:2])


def pkg_busy(proc="/proc"):
    """A switch to another NixOS version (or a package manager, say in a container) in progress: a reboot now could
    leave it half done. Net-guard and the scheduled reboot both wait for it."""
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        pids = []
    return any(_read_text(os.path.join(proc, p, "comm")) in PKG_COMMS and not _pkg_idle_helper(proc, p) for p in pids)
