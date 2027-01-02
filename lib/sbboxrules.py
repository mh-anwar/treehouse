"""What agents are told: the rules files, `box help`, the user's own rules, session hooks."""

import argparse
import grp
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

import sbcommon as sb
import sbhooks
from sbboxcore import (
    BRAND, CFG, HOME, ME, OWNER_LIMITS, STATUS_FILE, backup_note, fed_remote_json, machine_name, me_box, my_limits,
    portal_url, ports, projects_peers, reboot_days, size_text)
from sbboxagents import tools
from sbboxaccounts import T3_PROJECT_DIR, T3_PROJECT_DIR_MARK
from sbboxstatus import advice

BEGIN = "<!-- sharedbox:begin (managed automatically; edits inside this block are overwritten) -->"
END = "<!-- sharedbox:end -->"
AGENT_FILES = [".claude/CLAUDE.md", ".codex/AGENTS.md", ".gemini/GEMINI.md", ".config/opencode/AGENTS.md"]
# ~/AGENTS.md used to get the rules too, but Claude Code and opencode also read AGENTS.md in every folder above a
# project, so every session under the home folder loaded them twice (~1.5k tokens). Every agent has its own file
# above; the old block is taken out of these (and the file removed when nothing else is in it).
RETIRED_AGENT_FILES = ["AGENTS.md"]


def cmd_limits(a):
    if ME.pw_name not in sb.admin_users(CFG) or sb.registry().get("users", {}).get(ME.pw_name):
        sys.exit("box limits: only the owner accounts set their limits here. To get more disk or memory, ask "
                 "the owner: box request \"more disk please, because ...\"")
    if a.what == "disk" and a.value:
        if not a.value.isdigit() or not 1 <= int(a.value) <= 100000:
            sys.exit("box limits disk N: N is whole gigabytes, e.g. 50")
        own = sb.read_json(OWNER_LIMITS, {}) or {}
        own["DISK_BUDGET_GB"] = a.value
        os.makedirs(os.path.dirname(OWNER_LIMITS), exist_ok=True)
        sb.write_json(OWNER_LIMITS, own, mode=0o600)
        sync_agent_files(rule_notices())
    print(f"disk budget: {my_limits()['DISK_BUDGET_GB']}G (your agents are told to stay within it)")


# ---------- agent rules ----------

def render_rules(notices=()):
    with open(os.path.join(sb.SHARE_DIR, "AGENTS.md")) as f:
        tpl = f.read()
    tv = tools()
    sdk = CFG["ANDROID_SDK_ROOT"]
    android = ""
    if os.path.isdir(sdk):
        android = (f"- Android: SDK at `{sdk}` (`ANDROID_HOME`), JDK 21, read-only. A project that pins a missing version: raise "
                   "`compileSdk`/`buildToolsVersion` to an installed one, or `box request` it.")
    extras = []
    if "xvfb-run" in tv:
        extras.append("- Headless browsers (Playwright/Selenium/Puppeteer): install into your home and keep "
                      "the browser's sandbox on (it works here); `box help browsers` first.")
    extras.append("- To show a page, or have the user sign in to a website: T3's browser (`preview_open`; they press Take "
                  "control). Programs with a window: `box screen` (`box help screen`).")
    if android:
        extras.append(android)
    if ME.pw_name in sb.admin_users(CFG):
        extras.append("- This is the OWNER account: friends, invites and requests are `box help friends`, the machine's efficiency "
                      "`box tune`.")
    import sbbalance
    if len(sb.boxes(CFG)) > 1 and sbbalance.enabled(CFG):
        extras.append("- Other machines: T3 threads and delegates start where there is room, in Claude Code and Codex by themselves. "
                      f"Don't choose or write where, unless the work needs something only {me_box()} has; a file only here is "
                      f"{me_box()}:/path. Other agents: `box pick` (`box help machines`).")
    if "gh" in tv:
        extras.append("- GitHub: if `gh auth status` fails, sign the user in yourself (`box help logins`). Clones and CI: `box help git`.")
    nt = ""
    if notices:
        nt = "## Current notices (updated by the janitor)\n" + "\n".join(f"- {n}" for n in notices)
    return tpl.format(**rule_fields(extras, nt))


BASE_PATH_NOTE = ("It's served under that path (prefix stripped, `X-Forwarded-Prefix` set), so an app that "
                  "expects to live at `/` may need a base-path setting (Vite `base`, Next `basePath`, Streamlit "
                  "`--server.baseUrlPath`).")


def t3_idle_text():
    try:
        h = float(CFG.get("T3_IDLE_STOP_HOURS") or 0)
    except ValueError:
        h = 0
    return "never (T3_IDLE_STOP_HOURS=0 on this machine)" if h <= 0 else f"{h:g} hour" + ("" if h == 1 else "s")


def scratch_note():
    """`box help files`: when agent scratch in /tmp goes (sbclean.clean_scratch), or "" when that's off."""
    try:
        h = float(CFG.get("SCRATCH_CLEAN_HOURS") or 0)
    except ValueError:
        h = 0
    if h <= 0:
        return ""
    try:
        with open("/proc/mounts") as f:
            ram = any(ln.split()[1:3] == ["/tmp", "tmpfs"] for ln in f if len(ln.split()) > 2)
    except OSError:
        ram = False
    return (f" Agent scratch (`/tmp/claude-<uid>/...`) that nothing changed in for {h:g} hour"
            + ("" if h == 1 else "s") + " is deleted sooner" + (": `/tmp` is in RAM here, so keep big or lasting "
                                                               "files in your home." if ram else "."))


def db_idle_hours():
    try:
        return max(0.0, float(CFG.get("DB_IDLE_STOP_HOURS", "2") or 0))
    except ValueError:
        return 2.0


def db_idle_text():
    h = db_idle_hours()
    return "never (DB_IDLE_STOP_HOURS=0 on this machine)" if h <= 0 else f"{h:g} hour" + ("" if h == 1 else "s")


def db_idle_rule():
    """The AGENTS.md sentence about idle databases, or nothing where they never stop."""
    if db_idle_hours() <= 0:
        return ""
    return (f" Databases\n  nobody used for {db_idle_text()} stop by themselves, data kept: `docker start NAME` brings one back.")


def check_slots_text():
    import sbcheckq
    n = sbcheckq.slots(CFG, os.cpu_count())
    return str(n) if n else "any number of"


def machines_text():
    """`box help machines`: the linked machines, from BOXES (never hard-coded hosts or hardware)."""
    others = [(n, ip) for n, ip in sb.boxes(CFG).items() if n != machine_name()]
    if not others:
        return "Right now it's the only one."
    return ("The others: " + ", ".join(f"{n} (Tailscale {ip})" for n, ip in others)
            + ". Their hardware differs, so check before you move work there.")


def tools_text():
    """`box help requests`: what this machine really has. Names only: an agent asks --version when it matters."""
    tv = tools()
    out = [tv[k]["label"] for k in ("node", "python3", "uv", "go", "rustup", "java", "gcc", "git", "gh", "rg", "fd", "jq", "sqlite3",
                                    "tmux", "xvfb-run", "Xvfb", "adb", "xxd", "prettier") if k in tv]
    if sb.tools_profile(CFG) == "full":
        out += ["NumPy, Pillow and OpenCV in python3", "clang", "cmake", "ninja", "mold", "sccache", "Ruby", "PHP", ".NET", "Elixir", "ffmpeg", "ImageMagick", "LaTeX", "LibreOffice",
                "pandoc", "poppler", "tesseract", "graphviz", "QEMU", "Noto fonts with emoji and CJK", "psql/mysql/redis clients", "gdb",
                "valgrind", "strace", "shellcheck", "just", "hyperfine", "delta", "xh", "fzf", "bat", "yq (jq for YAML/TOML)"]
    return ", ".join(out) or "run `box agents` to see"


def docker_shared():
    """This account may use the machine's own Docker (NixOS: members of the docker group)."""
    return os.access("/run/docker.sock", os.R_OK | os.W_OK)


def docker_rootless():
    """Docker's rootless setup tool is on the PATH (Docker's docker-ce-rootless-extras package)."""
    return bool(shutil.which("dockerd-rootless-setuptool.sh"))


def rule_fields(extras=(), nt=""):
    """Values for the {placeholders} in AGENTS.md (always loaded) and HELP.md (`box help`, on demand)."""
    lim = my_limits()
    r = ports() or (0, 0)
    owner_t3 = None
    if ME.pw_name in sb.admin_users(CFG):
        owner_t3 = str(CFG.get("OWNER_T3_PORT") or "").strip() or "3773"
        owner_t3 = owner_t3 if owner_t3.isdigit() else "3773"
    return dict(
        docker_rule=("Docker is ready to use: `box help docker`." if docker_shared() else
                     "Docker works rootless: `box help docker`." if docker_rootless() else
                     "Docker isn't installed on this machine yet: `box help docker`."),
        docker_missing=("Docker is ready for this account: the machine's own, no setup and no DOCKER_HOST. Skip the rootless\n"
                        "steps below (its images live in /var/lib/docker); the rest applies. What rootless accounts do:\n"
                        if docker_shared() else "" if docker_rootless() else
                        "Docker isn't installed on this machine yet. Ask for it with `box request \"install Docker "
                        "with its rootless extras\"` (or the owner installs it); then this applies:\n"),
        port_range=(f"your range: {r[0]}-{r[1]}" if r != (0, 0) else
                    "this account has no fixed range: pick a free port with `ss -ltn` and pass `--port N`"),
        t3_ports_line=(f"Ports {r[0]} and {r[1]} are its: don't use them." if r != (0, 0) else
                       f"Port {owner_t3} is its: don't use it." if owner_t3 else ""),
        host=machine_name(), ip=sb.tailscale_ip4() or socket.gethostname(), user=ME.pw_name, machines=machines_text(),
        mem_high=lim["MEMORY_HIGH"], mem_max=size_text(lim["MEMORY_MAX"]), tasks=lim["TASKS_MAX"],
        mem_low=size_text(lim.get("MEMORY_LOW")) or size_text(lim["MEMORY_MAX"]),
        oom_seconds=CFG.get("OOM_PRESSURE_SECONDS", "30"),
        boost_mem=size_text(lim["MEMORY_MAX"]), boost_hours=CFG["BOOST_HOURS"],  # old templates only
        disk=f"{lim['DISK_BUDGET_GB']} GB", ports=f"{r[0]}-{r[1]}", t3_ports=f"{r[0]} and {r[1]}",
        t3_quiet=CFG.get("T3_RESTART_QUIET_MIN") or "20", t3_idle=t3_idle_text(), db_idle=db_idle_text(), db_idle_rule=db_idle_rule(),
        backup_note=backup_note(),
        docker_jobs=(sb.docker_job_slots(CFG) or "any number of"), docker_job_mem=sb.docker_job_mem(CFG),
        ports_line=(f"Ports: **{r[0]}-{r[1]}** only (the first and last are the user's T3)." if r != (0, 0) else
                    "Ports: no fixed range for this account; check `ss -ltn` and pick a free one."),
        project_ttl=CFG["PROJECT_TTL_DAYS"], warn=CFG["WARN_DAYS"],
        cache_ttl=CFG["CACHE_TTL_DAYS"], clean_when=clean_when(),
        tmp_ttl=CFG["TMP_TTL_DAYS"], reboot_time=CFG["REBOOT_TIME"], updates=updates_text(),
        scratch_note=scratch_note(),
        reboot_days=(f"It also reboots {sb.reboot_schedule_text(CFG)}, whether or not there are updates; that "
                     "reboot waits up to 2 hours while an agent is mid-turn.") if reboot_days() else "",
        archive_days=CFG["ARCHIVE_DAYS"], brand=BRAND,
        tools=tools_text(), extras="\n".join(extras), notices=nt, portal=portal_url(), shared_dir=CFG["SHARED_DIR"],
        sudo_section=(HAS_SUDO.format(user=ME.pw_name, host=socket.gethostname()) if sudo_mode() == "yes" else NO_SUDO),
        serve_public=(f"\n- Public link (behind this site's sign-in, only for this user): `{sb.public_url(CFG)}/p/<port>/` (any port of the range but the first)."
                      f" {BASE_PATH_NOTE}" if sb.public_url(CFG) and r != (0, 0) else ""),  # the gate opens only ports of a range
        shared_public=(f"\n- Public link (behind this site's sign-in, for every member): `{sb.public_url(CFG)}/s/NAME/`."
                       f" {BASE_PATH_NOTE}" if sb.public_url(CFG) and sb.cfg_bool(CFG, "SHARED_PUBLIC_LINKS") else ""),
        connect=connect_text(),
        check_slots=check_slots_text(), check_hold=CFG.get("CHECK_HOLD_MAX_MIN") or "30",
        hackathon_rule=("\n- Hackathon mode is on: at its start, run `box hackathon check --fix` (`box help hackathon`)."
                        if CFG.get("HACKATHON") == "1" else ""),
        shared_ports="{}-{}".format(sb.cfg_int(CFG, "SHARED_PORT_BASE"),
                                    sb.cfg_int(CFG, "SHARED_PORT_BASE") + sb.cfg_int(CFG, "SHARED_PORT_COUNT") - 1))


HOME_TOOLS = ("Tools go in your home (`npm i -g`, `uv tool install`, `pipx`, `cargo install`, `go install`), system packages "
              "through `box install PKG`\n  (nixpkgs names; there is no `apt`). Never a copy of the coding agents, nor their self-updaters.")
NO_SUDO = "- No sudo, ever: don't run it and don't ask anyone for root. " + HOME_TOOLS
HAS_SUDO = ("- " + HOME_TOOLS + "\n- `{user}` can use `sudo` without a password on {host}: only for machine setup the task needs, and say what you "
            "ran. Never for other people's\n  accounts, SSH, the firewall, the network or the kernel unless the user asked.")


def sudo_mode():
    """"yes" when this account can run sudo without a password, else "no". Only asks sudo (`sudo -n true`, never a
    prompt) when the account is in a sudo group, so accounts without it don't leave "not in sudoers" lines in the log."""
    if os.geteuid() == 0:
        return "yes"
    try:
        groups = {grp.getgrgid(g).gr_name for g in os.getgroups()}
    except (KeyError, OSError):
        groups = set()
    # a sudoers.d grant (e.g. the owner account) isn't a group: admins and the owner always ask sudo itself
    trusted = ME.pw_name in sb.admin_users(CFG) or ME.pw_name == (getattr(sb.owner_account(CFG), "pw_name", ""))
    if not (groups & {"sudo", "wheel", "admin"} or trusted) or not shutil.which("sudo"):
        return "no"
    try:
        r = subprocess.run(["sudo", "-n", "true"], capture_output=True, timeout=10, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return "no"
    return "yes" if r.returncode == 0 else "no"


def connect_text():
    """`box help connect`: how this user's laptop agent connects (SSH through Cloudflare), or why it can't yet."""
    pub, ssh_host = sb.public_url(CFG), sb.ssh_host(CFG)
    if not ssh_host:
        return ("SSH through Cloudflare isn't turned on for this machine"
                + (f" (ask the owner to turn on SSH for the public site, {pub})" if pub
                   else " (it needs the Cloudflare login; until then they connect over Tailscale)") + ".")
    return (f"It's on: their laptop reaches this account with `ssh {ME.pw_name}@{ssh_host}` through "
            f"`cloudflared access ssh`. The ready prompt for their agent is on {pub}/_box/me (Account tab, "
            f"More options, Terminal access, a Copy button) and at {pub}/_box/connect.md (behind their login).")


def clean_when():
    """'every Sunday' / 'off on this machine' for HELP.md's clean topic."""
    import sbweekly
    if not sbweekly.enabled(CFG):
        return "only on demand on this machine (the owner turned the weekly run off)"
    names = dict(zip(sbweekly.DAYS, ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")))
    return f"every {names[sbweekly.weekday(CFG)]}"


def help_topics():
    """topic -> text from HELP.md ('@@ name' headers), placeholders filled in."""
    try:
        with open(os.path.join(sb.SHARE_DIR, "HELP.md")) as f:
            raw = f.read()
    except OSError:
        return {}
    fields = rule_fields()
    out = {}
    for chunk in raw.split("@@ ")[1:]:
        name, _, body = chunk.partition("\n")
        out[name.strip()] = body.format(**fields).strip()
    # made from the code, so they can't drift: the words people see, and every command
    out["words"] = ("The words treehouse uses with people, one meaning each. Use them with the user too.\n"
                    + "\n".join(f"- {t}: {d.format(machine=fields['host'])}" for t, d in sb.GLOSSARY))
    out["commands"] = commands_text()
    return out


TOPIC_LINES = {  # `box help`: one line per topic (a test checks every topic has one)
    "logins": "signing the user in to Claude, ChatGPT, Gemini, GitHub and the T3 app",
    "files": "where projects live, when they're archived, handing files to the user",
    "clean": "the weekly cleanup of caches that rebuild themselves",
    "janitor": "what finished agent sessions left running, and what the cleanup stops",
    "memory": "memory limits, what happens when it runs out, what's running",
    "git": "faster clones and CI",
    "reboots": "nightly restarts: what comes back, what doesn't",
    "servers": "keeping a server running: describe it, protect it, logs",
    "shared": "group servers the whole group owns",
    "browsers": "showing a page, sign-ins to websites, and headless browsers for tests",
    "screen": "a private screen for desktop programs, which the user can watch and take over",
    "skills": "extra abilities for agents, installed on request",
    "updates": "how treehouse and the coding agents stay up to date, and what an update changed",
    "t3": "T3's version, its restarts onto new releases, and sleep when unused",
    "connect": "the T3 app on the user's phone or laptop, and their laptop's agent",
    "requests": "asking the owner for a program or a change; problem reports",
    "friends": "(owner) friends, invites, requests, the machine list",
    "lean": "finding and fixing wasted memory and CPU",
    "tune": "how efficient the machine itself is, and its BIOS settings for a server",
    "power": "(owner) turning machines on and off from another one",
    "network": "how the machine recovers its network by itself",
    "recovery": "(owner) machines that fix each other: startup fallback, alerts, recovery SSH",
    "docker": "Docker for your account",
    "checks": "tests, type checks and builds: turns, memory, running on another machine",
    "known": "known problems: what you see, how to check, what to do, what is still open",
    "hackathon": "hackathon mode: what changes while it's on",
    "newmachine": "set up a new machine from an old or empty PC with a USB stick",
    "team": "a shared task board, notes and code for people working on one project",
    "machines": "the linked machines, and when to move work there",
    "joining": "(owner) adding a machine to the linked ones, and removing one",
    "projects": "the same project on all the user's machines",
    "workspaces": "agents whose project needs a database or an app, on another machine",
    "msg": "messages between people and their agents",
    "where": "where someone is, and your own status",
    "me": "the user's own agent history (~/me)",
    "telemetry": "what the machine did minute by minute",
    "guard": "shell commands Claude Code refuses here, and why",
    "vulns": "the nightly check for known security holes in installed tools",
    "crashes": "crashes in treehouse itself and the one agent thread that fixes them",
    "problems": "problems on the machines, each handed to one agent thread that fixes it",
    "rules": "the rules every agent gets, and the user's own rules on all their machines",
    "settings": "everything on the dashboard, as commands",
    "backup": "the regular backup, how often it runs, and backing up to another linked machine",
    "drives": "this machine's drives, what each is used for, and setting one up",
    "records": "everything about each machine and laptop, for the day one doesn't come back",
    "words": "the words treehouse uses with people",
    "commands": "every box command, one line each",
}


MAIN_COMMANDS = (  # `box -h` and `box help commands` lead with these
    ("status", "usage, limits and what needs attention"), ("running", "what runs for you, with memory and age"),
    ("serve", "keep a server of yours running (box help servers)"), ("shared", "the group's servers"),
    ("login", "sign in to Claude, ChatGPT, Gemini, GitHub, the T3 app"), ("t3", "your T3: start it, pair a browser"),
    ("msg", "messages between people (box help msg)"), ("where", "where someone is"),
    ("request", "ask the owner for a program or a change"), ("restore", "bring back an archived project"),
    ("issue", "note what about the machine slowed you down, for the owner"),
    ("projects", "projects on all your machines"), ("help", "box help <topic>: details, read on demand"))


def commands_text():
    """`box help commands`: the main commands, then every other one with its line (internal `_` ones never)."""
    subs = parser_commands()
    main = dict(MAIN_COMMANDS)
    out = ["Main commands:"] + [f"  box {k:<11} {v}" for k, v in MAIN_COMMANDS]
    rest = sorted(k for k in subs if k not in main and not k.startswith("_") and k not in HIDDEN_COMMANDS)
    out.append("\nEverything else:")
    out += [f"  box {k:<11} {subs[k] or ''}".rstrip() for k in rest]
    out.append("\nEach command's options: box COMMAND -h.")
    return "\n".join(out)


HIDDEN_COMMANDS = ("heavy", "boost", "machines")  # old names (box machines = box boxes) and old scripts  # still accepted from old scripts, never offered


def parser_commands():
    """{name: one-line help} of every `box` subcommand, from the real parser."""
    from sbboxcli import build_parser
    p = build_parser()
    for act in p._actions:
        if isinstance(act, argparse._SubParsersAction):
            return {k: (p.cmd_helps.get(k) or "").split("(box help")[0].strip() for k in act.choices}
    return {}


def cmd_help(a):
    topics = help_topics()
    if not topics:
        sys.exit("box help: the help file is missing on this machine (HELP.md). Tell the owner; "
                 "meanwhile `box rules` has the basics.")
    a.topic = {"boxes": "machines", "machine": "machines", "accounts": "logins", "server": "servers",
               "glossary": "words", "command": "commands"}.get(a.topic, a.topic)
    if a.topic and a.topic in topics:
        print(topics[a.topic])
        return
    if a.topic == "all":
        print("\n\n".join(f"## {k}\n{v}" for k, v in topics.items()))
        return
    out = sys.stderr if a.topic else sys.stdout
    if a.topic:
        print(f"box help: there's no topic called {a.topic!r}.", file=out)
    print("box help <topic>: details agents read on demand. Topics:", file=out)
    for k in topics:
        print(f"  {k:<10} {TOPIC_LINES.get(k, '')}".rstrip(), file=out)
    print("  all        every topic at once", file=out)
    print("\nevery command: box help commands", file=out)
    if a.topic:
        sys.exit(2)


def updates_text():
    """First sentence of the Reboots section in AGENTS.md: how this machine gets its updates."""
    return ("Security updates install automatically every night. When one needs a reboot (usually a kernel "
            "update), the machine")


def sync_agent_files(notices=()):
    block = f"{BEGIN}\n{render_rules(notices)}{team_rules()}{own_rules_section()}\n{END}"
    for rel in AGENT_FILES:
        p = os.path.join(HOME, rel)
        try:
            with open(p) as f:
                cur = f.read()
        except FileNotFoundError:
            cur = ""
        b, e_ = cur.find(BEGIN), cur.find(END)
        if b != -1 and e_ > b:
            new = cur[:b] + block + cur[e_ + len(END):]
        else:
            # no block yet, or a damaged one (a marker missing or out of order): drop any stray markers' lines and
            # put a fresh block on top, so the file never grows a second copy
            kept = "\n".join(ln for ln in cur.splitlines() if BEGIN not in ln and END not in ln).strip()
            new = block + ("\n\n" + kept + "\n" if kept else "\n")
        if new != cur:
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write(new)
    for rel in RETIRED_AGENT_FILES:
        p = os.path.join(HOME, rel)
        try:
            with open(p) as f:
                cur = f.read()
        except OSError:
            continue
        b, e_ = cur.find(BEGIN), cur.find(END)
        if b == -1 or e_ < b:
            continue
        rest = (cur[:b] + cur[e_ + len(END):]).strip()
        if rest:
            with open(p, "w") as f:
                f.write(rest + "\n")
        else:
            os.unlink(p)


def own_rules_path():
    return os.path.join(HOME, ".sharedbox", "rules.md")


OWN_RULES_MAX = 16_000  # bytes: it's loaded in every agent session, so a runaway file must not swamp them


def own_rules_read():
    """(text, mtime) of the user's own rules file, or (None, 0) when there isn't one."""
    try:
        with open(own_rules_path()) as f:
            return f.read(), os.stat(own_rules_path()).st_mtime
    except OSError:
        return None, 0


def own_rules_section():
    """The user's own rules for the managed agent block ("" when they have none). They live in one file,
    ~/.sharedbox/rules.md, copied to all their machines, so every agent (Claude, Codex, Gemini, opencode) on every
    machine gets the same text and nobody keeps several files in step by hand."""
    text, _ = own_rules_read()
    text = (text or "").strip()
    if not text:
        return ""
    if len(text.encode()) > OWN_RULES_MAX:
        text = text.encode()[:OWN_RULES_MAX].decode(errors="ignore").rsplit("\n", 1)[0] + \
            f"\n(cut at {OWN_RULES_MAX // 1000} KB: the rest of ~/.sharedbox/rules.md is not loaded)"
    return ("\n\n## The user's own rules\nFrom `~/.sharedbox/rules.md`, the same on all their machines; change them "
            "there, never here (`box help rules`).\n\n" + text + "\n")


def own_rules_write(text, mtime):
    """Put this text in the rules file with the given time (the time of the edit it came from), atomically."""
    os.makedirs(os.path.dirname(own_rules_path()), mode=0o700, exist_ok=True)
    tmp = f"{own_rules_path()}.tmp-{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(text)
    os.utime(tmp, (mtime, mtime))
    os.replace(tmp, own_rules_path())


def own_rules_sync(peers):
    """Make the rules file the same on all this person's machines: the most recently edited copy wins (an emptied
    file counts as an edit; a machine with no file yet just receives). Then refresh this machine's agent files.
    Returns {machine: "same" | "sent" | "received" | error text}."""
    text, mtime = own_rules_read()
    there = {}
    for name, dest in peers.items():
        r = fed_remote_json(dest, "box _rules-export", timeout=60)
        if not r.get("ok"):
            there[name] = {"error": "needs a treehouse update" if "invalid choice" in str(r.get("error")) else
                           str(r.get("error") or "no answer")}
        else:
            there[name] = r
    out = {}
    newest = max((r for r in there.values() if r.get("text") is not None and "error" not in r),
                 key=lambda r: r.get("mtime") or 0, default=None)
    if newest and (text is None or newest["mtime"] > mtime) and newest["text"] != text:
        own_rules_write(newest["text"], newest["mtime"])
        text, mtime = newest["text"], newest["mtime"]
        for name, r in there.items():
            if r is newest:
                out[name] = "received"
    for name, r in there.items():
        if name in out:
            continue
        if "error" in r:
            out[name] = r["error"]
        elif text is None or r.get("text") == text:
            out[name] = "same" if r.get("text") == text else "has rules, this machine none"
        else:
            p = fed_remote_json(peers[name], "box _rules-import", json.dumps({"text": text, "mtime": mtime}), timeout=60)
            out[name] = "sent" if p.get("changed") else ("same" if p.get("ok") else str(p.get("error") or "no answer"))
    sync_agent_files(rule_notices())
    return out


def cmd_rules_export(a):
    """Another of this person's machines asks for the rules file (`box rules sync`, the ~15-minute tick)."""
    text, mtime = own_rules_read()
    print(json.dumps({"ok": True, "text": text, "mtime": mtime}))


def cmd_rules_import(a):
    """Another of this person's machines sends a newer rules file. Kept only if it really is newer."""
    try:
        req = json.loads(sys.stdin.read(OWN_RULES_MAX * 4))
        text, mtime = str(req["text"]), float(req["mtime"])
    except (ValueError, KeyError, TypeError):
        print(json.dumps({"ok": False, "error": "bad request"}))
        return
    cur, cur_m = own_rules_read()
    changed = cur != text and (cur is None or mtime > cur_m)
    if changed:
        own_rules_write(text, mtime)
        sync_agent_files(rule_notices())
    print(json.dumps({"ok": True, "changed": changed}))


def load_cmd_guard():
    """lib/sharedbox-cmd-guard as a module (next to box, installed or in the repo), or None."""
    import importlib.machinery
    import importlib.util
    here = os.path.dirname(os.path.realpath(__file__))
    for p in (os.path.join(here, "sharedbox-cmd-guard"), GUARD_HOOK):
        if os.path.exists(p):
            loader = importlib.machinery.SourceFileLoader("cmd_guard", p)
            mod = importlib.util.module_from_spec(importlib.util.spec_from_loader("cmd_guard", loader))
            loader.exec_module(mod)
            return mod
    return None


def rules_report(days):
    """How often agents broke the machine rules in the last `days` days, from ~/me/agents.db (every machine, every
    agent). The guard's own checks run over the shell commands agents ran, so the report counts exactly what it would
    refuse; plus shells that killed themselves and `localhost` links given to a user who isn't at this machine.
    A rule nobody breaks is a candidate to drop from the always-loaded text; one broken often wants enforcing."""
    import sbme
    guard = load_cmd_guard()
    since = time.time() - days * 86400
    con = sbme.connect(sbme.db_path(HOME), readonly=True)
    try:
        shells = con.execute("SELECT s.agent, t.input FROM tool_calls t JOIN sessions s ON s.id=t.sid "
                             "WHERE t.ts > ? AND t.name IN ('Bash', 'exec', 'shell', 'exec_command', 'local_shell')",
                             (since,)).fetchall()
        killed = con.execute("SELECT count(*) FROM tool_calls WHERE ts > ? AND (input LIKE '%pkill%' OR input LIKE "
                             "'%pgrep%') AND (output LIKE 'Exit code 143%' OR output LIKE 'Exit code 144%')",
                             (since,)).fetchone()[0]
        local = con.execute("SELECT count(*) FROM messages WHERE ts > ? AND role='assistant' AND "
                            "(text LIKE '%http://localhost%' OR text LIKE '%http://127.0.0.1%')", (since,)).fetchone()[0]
    finally:
        con.close()
    names = {"pkill": "pkill -f (kills its own shell)", "pgrep": "pgrep -f into kill (kills its own shell)",
             "nohup": "nohup/setsid/disown (hidden processes)", "Don't wrap": "timeout around a test or build",
             "Don't poll": "polling a background task's output"}
    counts = {v: {} for v in names.values()}
    for agent, cmd in shells:
        why = guard.decide({"command": cmd or ""}) if guard else None
        if why:
            key = next((v for k, v in names.items() if why.lstrip("`").startswith(k)), None)
            if key:
                counts[key][agent] = counts[key].get(agent, 0) + 1
    return {"days": days, "shell_commands": len(shells), "breaks": counts, "shells_killed_themselves": killed,
            "localhost_links": local, "guard": bool(guard)}


def cmd_rules(a):
    if a.op == "report":
        try:
            r = rules_report(a.days)
        except Exception as e:  # noqa: BLE001
            sys.exit(f"box rules report: no agent history to read yet ({e}). `box me ingest` builds it.")
        if a.json:
            print(json.dumps(r))
            return
        print(f"Machine rules broken in the last {r['days']} days, over {r['shell_commands']} shell commands "
              "(all your machines, ~/me):")
        for name, by in r["breaks"].items():
            total = sum(by.values())
            detail = ", ".join(f"{k} {n}" for k, n in sorted(by.items(), key=lambda kv: -kv[1]))
            print(f"  {total:5}  {name}" + (f"  ({detail})" if detail else ""))
        print(f"  {r['shells_killed_themselves']:5}  shells that killed themselves (exit 143/144 after pkill/pgrep)")
        print(f"  {r['localhost_links']:5}  localhost links in replies (the user isn't at this machine)")
        if not r["guard"]:
            print("(the command guard isn't installed here, so the first five can't be counted)")
        return
    if a.op == "sync":
        res = own_rules_sync(projects_peers())
        if a.json:
            print(json.dumps({"ok": True, "machines": res}))
            return
        text, _ = own_rules_read()
        print(f"Your own rules ({own_rules_path()}): " + ("none yet" if text is None else f"{len(text.encode())} bytes")
              + "; this machine's agent files are up to date.")
        for name, st in res.items():
            print(f"  {name}: {st}")
        if not res:
            print("  (this is your only machine)")
        return
    print(render_rules() + team_rules() + own_rules_section())


CLAUDE_HOOK = "box status --agent"
CLAUDE_HOOK_MARK = os.path.join(HOME, ".sharedbox", "claude-hook-added")


def sync_claude_hook():
    """Existing accounts get the SessionStart hook new ones get from skel (~/.claude/settings.json), once:
    merged in without touching anything else; a file that isn't valid JSON is left alone, and if the user
    removes the hook later it stays removed."""
    if os.path.exists(CLAUDE_HOOK_MARK):
        return
    path = os.path.join(HOME, ".claude", "settings.json")
    try:
        with open(path) as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = {}
    except (OSError, ValueError):
        return
    if not isinstance(cfg, dict):
        return
    hooks = cfg.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        return
    start = hooks.setdefault("SessionStart", [])
    if not isinstance(start, list):
        return
    have = any(isinstance(g, dict) and any(isinstance(h, dict) and str(h.get("command", "")).startswith(CLAUDE_HOOK)
                                           for h in (g.get("hooks") or []) if isinstance(g.get("hooks"), list))
               for g in start)
    if not have:
        start.append({"hooks": [{"type": "command", "command": CLAUDE_HOOK}]})
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        try:
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        except OSError:
            pass
        os.replace(tmp, path)
    os.makedirs(os.path.dirname(CLAUDE_HOOK_MARK), exist_ok=True)
    open(CLAUDE_HOOK_MARK, "a").close()


GUARD_HOOK = sbhooks.GUARD_HOOK  # lib/sharedbox-cmd-guard: refuses a few self-defeating commands


def sync_guard_hook():
    """Claude Code gets the command guard (a PreToolUse hook on Bash), once (lib/sbhooks.py). Codex isn't given one:
    its hooks need a person to trust them first."""
    sbhooks.add_pretool_hook(HOME, "guard-hook-added", "Bash", GUARD_HOOK)


BALANCE_HOOK = sbhooks.BALANCE_HOOK  # lib/sbplace.py: new T3 threads go to a machine with room


def sync_balance_hook():
    """Claude Code gets the agent-balancing hook on T3's thread-starting tools (lib/sbplace.py)."""
    import sbbalance
    sbhooks.replace_command(HOME, sbhooks.BALANCE_HOOK_OLD, BALANCE_HOOK)   # the earlier one failed closed
    sbhooks.replace_matcher(HOME, BALANCE_HOOK, sbbalance.HOOK_MATCHER_OLD, sbbalance.HOOK_MATCHER)
    sbhooks.add_pretool_hook(HOME, "balance-hook-added", sbbalance.HOOK_MATCHER, BALANCE_HOOK,
                             same=("box _balance-hook", sbhooks.BALANCE_HOOK_OLD))


LEGACY_HOOK = "box _auto-issues"  # an early session-start hook; `box status --agent` does the same work now


def drop_legacy_hook():
    """Remove the old `box _auto-issues` SessionStart hook where `box status --agent` is also there: it ran the
    same checks a second time at every session start (~0.1 s)."""
    path = os.path.join(HOME, ".claude", "settings.json")
    try:
        with open(path) as f:
            cfg = json.load(f)
        start = cfg["hooks"]["SessionStart"]
    except (OSError, ValueError, KeyError, TypeError):
        return
    if not isinstance(start, list):
        return

    def cmds(g):
        hs = g.get("hooks") if isinstance(g, dict) else None
        return [str(h.get("command", "")) for h in hs if isinstance(h, dict)] if isinstance(hs, list) else []
    if not any(c.startswith(CLAUDE_HOOK) for g in start for c in cmds(g)):
        return
    keep = [g for g in start if not (cmds(g) and all(c.startswith(LEGACY_HOOK) for c in cmds(g)))]
    if len(keep) == len(start):
        return
    cfg["hooks"]["SessionStart"] = keep
    tmp = f"{path}.tmp-{os.getpid()}"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        json.dump(cfg, f, indent=2)
        f.write("\n")
    try:
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
    except OSError:
        pass
    os.replace(tmp, path)


def sync_t3_project_dir():
    """T3's "Add project" folder picker starts in the home folder, once per account. Some accounts had
    ~/Projects (and a short-lived treehouse release set ~/projects), which confused people. Any other folder
    someone picked is kept, and so is a later change of theirs. A running T3 watches the file and picks this up."""
    if os.path.exists(T3_PROJECT_DIR_MARK):
        return
    path = os.path.join(os.environ.get("T3CODE_HOME") or os.path.join(HOME, ".t3"), "userdata", "settings.json")
    try:
        with open(path) as f:
            cfg = json.load(f)
    except FileNotFoundError:
        cfg = None  # T3's own default is the home folder already
    except (OSError, ValueError):
        return
    cur = cfg.get("addProjectBaseDirectory") if isinstance(cfg, dict) else None
    if isinstance(cur, str) and cur.rstrip("/") in ("~/Projects", "~/projects", os.path.join(HOME, "Projects")):
        cfg["addProjectBaseDirectory"] = T3_PROJECT_DIR
        tmp = f"{path}.tmp-{os.getpid()}"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(cfg, f, indent=2)
            f.write("\n")
        try:
            os.chmod(tmp, os.stat(path).st_mode & 0o777)
        except OSError:
            pass
        os.replace(tmp, path)
    os.makedirs(os.path.dirname(T3_PROJECT_DIR_MARK), exist_ok=True)
    open(T3_PROJECT_DIR_MARK, "a").close()


GRADLE_IDLE = "org.gradle.daemon.idletimeout"


def sync_gradle_idle():
    """Accounts that were here before treehouse (the owner account) get the idle time new ones get from skel, once:
    Gradle otherwise keeps every finished build's daemon for 3 hours, and six of them held 8 GB of a 32 GB machine.
    Only that line: memory sizes in this file would win over a project's own. A value somebody set stays."""
    folder, mark = os.path.join(HOME, ".gradle"), os.path.join(HOME, ".sharedbox", "gradle-idle-added")
    if os.path.exists(mark) or not os.path.isdir(folder):
        return
    path = os.path.join(folder, "gradle.properties")
    try:
        with open(path, encoding="latin-1") as f:
            cur = f.read()
    except FileNotFoundError:
        cur = ""
    if not re.search(rf"^\s*{re.escape(GRADLE_IDLE)}\s*[=:\s]", cur, re.M):
        with open(path, "a", encoding="latin-1") as f:   # appended, so a symlink to somebody's dotfiles stays one
            f.write(("\n" if cur and not cur.endswith("\n") else "")
                    + f"# treehouse: a build's helper leaves after 15 idle minutes, not 3 hours\n{GRADLE_IDLE}=900000\n")
    os.makedirs(os.path.dirname(mark), exist_ok=True)
    open(mark, "a").close()


def sync_hooks():
    try:
        drop_legacy_hook()
    except OSError:
        pass
    try:
        sync_claude_hook()
    except OSError:
        pass  # a broken ~/.claude must never stop rules from syncing
    try:
        sync_guard_hook()
    except OSError:
        pass
    try:
        sync_balance_hook()
    except OSError:
        pass
    try:
        sync_t3_project_dir()
    except OSError:
        pass
    try:
        sync_gradle_idle()
    except OSError:
        pass


def cmd_init_home(a):
    key = sys.stdin.read().strip()
    os.umask(0o077)
    for d in ("services", "keep", ".sharedbox", ".ssh"):
        os.makedirs(os.path.join(HOME, d), exist_ok=True)
    with open(os.path.join(HOME, ".ssh", "authorized_keys"), "w") as f:
        f.write(key + "\n")
    os.chmod(os.path.join(HOME, ".ssh"), 0o700)
    os.chmod(os.path.join(HOME, ".ssh", "authorized_keys"), 0o600)
    skel = os.path.join(sb.SHARE_DIR, "skel")
    for root, _, files in os.walk(skel):
        for fn in files:
            src = os.path.join(root, fn)
            dst = os.path.join(HOME, os.path.relpath(src, skel))
            if os.path.exists(dst):
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with open(src) as f:
                txt = f.read()
            with open(dst, "w") as f:
                f.write(txt)
    sync_agent_files()
    sync_hooks()


NOTICE_KEYS = ("SECURITY", "DELETED", "ARCHIVED", "OVER", "REBOOT")


def rule_notices(box=None, janitor=None):
    """Notices worth baking into agent rule files (the long-lived ones)."""
    if janitor is None:
        janitor = sb.read_json(STATUS_FILE, {}) or {}
    out = [n for n in advice({"box": box or sb.box_load(), "live": {}, "janitor": janitor})
           if any(k in n for k in NOTICE_KEYS)]
    # baked into every agent's instructions: keep it short (the full list is in `box status`)
    return out[:5] + ([f"...and {len(out) - 5} more: run `box status`."] if len(out) > 5 else [])


def drop_build_throttle():
    """Older versions capped build parallelism in new homes (MAKEFLAGS=-j2, Gradle workers): take out exactly
    those lines from the files we wrote, so builds use the machine. Idempotent; anything else is left alone."""
    files = {os.path.join(HOME, ".config", "environment.d", "60-sharedbox.conf"):
             re.compile(r"^(MAKEFLAGS=-j\d+|CMAKE_BUILD_PARALLEL_LEVEL=\d+|CARGO_BUILD_JOBS=\d+)$"),
             os.path.join(HOME, ".gradle", "gradle.properties"):
             re.compile(r"^(org\.gradle\.workers\.max=\d+|org\.gradle\.parallel=false)$")}
    for path, pat in files.items():
        try:
            with open(path) as f:
                cur = f.read()
        except OSError:
            continue
        if not cur or "sharedbox" not in cur.splitlines()[0]:
            continue  # not our file
        new = "".join(ln for ln in cur.splitlines(keepends=True) if not pat.match(ln.strip()))
        new = new.replace("this machine is shared. Keep builds polite.", "")
        if new != cur:
            with open(path, "w") as f:
                f.write(new)


def cmd_sync_rules(a):
    try:
        drop_build_throttle()
    except OSError:
        pass
    sync_agent_files(rule_notices())
    sync_hooks()
    print(json.dumps({"synced": True}))


def team_rules():
    """Team section for the managed agent block while this user is in a team ("" otherwise)."""
    try:
        import sbteam
        return sbteam.rules_section(ME.pw_name, CFG)
    except Exception:  # noqa: BLE001 - never break the rules sync
        return ""
