"""box: your view of this treehouse machine, and everything your dashboard does, as commands.
Agents: `box help` lists the topics (rules and details, read on demand)."""

import argparse
import os
import sys

import sbcommon as sb
import sbcrash
from sbboxcore import CFG, HOME, ME
from sbboxask import auto_issues, cmd_issue, cmd_issues, cmd_report_bug, shared_request
from sbboxagents import cmd_agents, cmd_install, cmd_request, cmd_setup, cmd_updates, cmd_welcome
from sbboxserve import (
    cmd_boost, cmd_clean, cmd_heavy, cmd_janitor, cmd_ports, cmd_restore, cmd_running, cmd_serve, cmd_vulns,
    cmd_weekly_clean, cmd_worktrees)
from sbboxpeople import cmd_friends, cmd_invite, cmd_shared, cmd_skills
from sbboxt3 import cmd_t3, cmd_t3_guard, cmd_t3_wake
from sbboxskills import cmd_skills_repo
from sbboxfed import cmd_fed_user
from sbboxcrash import cmd_crash, cmd_machine_trouble
from sbboxproblems import cmd_problems
from sbboxnews import cmd_news
from sbboxt3tick import cmd_agent_check, cmd_busy, cmd_t3_tick
from sbboxstatus import cmd_backup, cmd_hackathon, cmd_reboot, cmd_status, cmd_swarm
from sbboxrules import (
    MAIN_COMMANDS, cmd_help, cmd_init_home, cmd_limits, cmd_rules, cmd_rules_export, cmd_rules_import,
    cmd_sync_rules)
from sbboxmachines import (
    cmd_laptop, cmd_maintenance, cmd_power, cmd_record, cmd_shutdown, cmd_tune, cmd_wake, machines_join, machines_main,
    machines_roles)
from sbboxprojects import (
    cmd_cache_pass, cmd_drives, cmd_drives_pass, cmd_me, cmd_me_export, cmd_me_key, cmd_me_move, cmd_me_private_peer,
    cmd_me_tick, cmd_pass, cmd_projects, cmd_projects_here,
    cmd_projects_sync, cmd_scratch_pass, cmd_teammates, cmd_telegram, cmd_telemetry, cmd_telemetry_export, projects_remote,
    projects_t3_add)
from sbboxportal import LOGIN_KEYS, cmd_login, cmd_portal, cmd_ssh_key
from sbboxrouter import cmd_router, cmd_router_tick
from sbboxsuccessor import cmd_copies, cmd_successor

TG_OPS = ("status", "link", "test", "notify", "unlink", "pin", "setup", "off")


def cmd_team(a):
    import sbteam
    sys.exit(sbteam.main(a.rest, CFG, request=lambda req: shared_request(req, 60)) or 0)


def build_parser():
    p = argparse.ArgumentParser(prog="box", description=__doc__, usage="box <command> [options]",
                                formatter_class=argparse.RawDescriptionHelpFormatter,
                                epilog="Owner: box friends, box invite, box hackathon (box help friends).\n"
                                       "Every command: box help commands. Details on a topic: box help <topic>.")
    s = p.add_subparsers(dest="sub", metavar="<command>", title="main commands")
    x = s.add_parser("limits", help="owner: the disk budget your agents see (`box limits disk 50`)")
    x.add_argument("what", nargs="?", choices=["disk"], default="disk"); x.add_argument("value", nargs="?")
    x.set_defaults(fn=cmd_limits)
    x = s.add_parser("status"); x.add_argument("--agent", action="store_true")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_status)
    s.add_parser("ports", help="your port range, and which ports are in use").set_defaults(fn=cmd_ports)
    x = s.add_parser("heavy"); x.add_argument("cmd", nargs=argparse.REMAINDER)  # = `heavy -- CMD`
    x.set_defaults(fn=cmd_heavy)
    x = s.add_parser("boost", help=argparse.SUPPRESS)  # gone (limits are dynamic); explains that
    x.add_argument("--why"); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_boost)
    x = s.add_parser("running", help="what runs for you: containers, databases, servers, agents, with RAM and age; "
                                     "stop KEY (only when the user asks)")
    x.add_argument("op", nargs="?", choices=["stop", "keep"]); x.add_argument("key", nargs="?")
    x.add_argument("--force", action="store_true", help="stop: also a server marked keep running (only when its "
                                                        "owner asked)")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_running)
    x = s.add_parser("janitor", help="what finished agent sessions left running and what the cleanup would stop; "
                                     "keep ID, stop ID (only when the user asks), act on|off (owner)")
    x.add_argument("op", nargs="?", choices=["keep", "stop", "act"]); x.add_argument("arg", nargs="?")
    x.add_argument("--all", action="store_true", help="(owner) every account's counts too")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_janitor)
    x = s.add_parser("serve")
    x.add_argument("action", choices=["add", "ls", "logs", "restart", "stop", "start", "rm", "describe", "keep",
                                      "hackathon"])
    x.add_argument("name", nargs="?"); x.add_argument("--port", type=int)
    x.add_argument("-f", "--follow", action="store_true")
    x.add_argument("cmd", nargs=argparse.REMAINDER); x.set_defaults(fn=cmd_serve)
    x = s.add_parser("shared", help="servers the whole group owns: ls, create, describe, set, start, stop, restart, "
                                    "rm, logs")
    x.add_argument("action", choices=["ls", "create", "describe", "set", "start", "stop", "restart", "rm", "logs"])
    x.add_argument("name", nargs="?"); x.add_argument("--port", type=int)
    x.add_argument("-n", "--lines", type=int, default=100); x.add_argument("--json", action="store_true")
    x.add_argument("cmd", nargs=argparse.REMAINDER); x.set_defaults(fn=cmd_shared)
    x = s.add_parser("clean", help="the weekly safe cleanup for your account, now (box help clean)")
    x.add_argument("--dry-run", action="store_true"); x.add_argument("--json", action="store_true")
    x.add_argument("-v", "--verbose", action="store_true", help="every folder, not one line per kind")
    x.set_defaults(fn=cmd_clean)
    x = s.add_parser("vulns", help="known security holes in the agents and installed tools, from the nightly check "
                     "(box help vulns)")
    x.add_argument("--all", action="store_true", help="medium and low ones too")
    x.add_argument("--limit", type=int, default=30); x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_vulns)
    x = s.add_parser("worktrees", help="agents' leftover git worktrees and why each is kept; clean: remove the ones "
                     "that are fully pushed and unused now (box help clean)")
    x.add_argument("op", nargs="?", default="ls", choices=["ls", "clean"])
    x.add_argument("-v", "--verbose", action="store_true"); x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_worktrees)
    x = s.add_parser("restore", help="put an archived project back in ~ (lists them without NAME)")
    x.add_argument("name", nargs="?"); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_restore)
    x = s.add_parser("rules", help="the rules your agents are given here; sync: copy your own rules "
                     "(~/.sharedbox/rules.md) to all your machines now; report: how often agents broke them "
                     "(box help rules)")
    x.add_argument("op", nargs="?", default="show", choices=["show", "sync", "report"])
    x.add_argument("--days", type=int, default=7, help="report: how far back")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_rules)
    s.add_parser("_rules-export").set_defaults(fn=cmd_rules_export)  # another of your machines, over SSH
    s.add_parser("_rules-import").set_defaults(fn=cmd_rules_import)  # another of your machines, over SSH
    x = s.add_parser("hackathon", help="develop freely until a set time: open installs; check [--fix]: every machine ready")
    x.add_argument("op", nargs="?", choices=["status", "on", "off", "check"])
    x.add_argument("--until", help='local end time, "YYYY-MM-DD HH:MM"')
    x.add_argument("--hours", type=float, help="or: end this many hours from now")
    x.add_argument("--fix", action="store_true", help="check: also fix what's safe and automatic")
    x.add_argument("--json", action="store_true", help="check: as JSON")
    x.add_argument("--repo", help="check: this project instead of the ones kept on all machines")
    x.add_argument("--users", help="friends who get open package requests too (the owner always does)")
    x.set_defaults(fn=cmd_hackathon)
    x = s.add_parser("backup", help="this machine's backup: where it goes, how often, the last one, the last "
                     "test restore; (owner) auto on|off, every HOURS, serve, allow MACHINE, to MACHINE (box help backup)")
    x.add_argument("op", nargs="?", choices=["status", "auto", "every", "keep", "serve", "allow", "deny", "forget", "key", "to"])
    x.add_argument("arg", nargs="?", help="a machine's name (`on`/`off` after auto, the hours after every, `off`/`reset-records` after serve)")
    x.add_argument("--all", action="store_true", help="auto, every, keep: on every linked machine too")
    x.add_argument("--at", type=int, help="every: the hour of the day one of them starts (0 to 23, local time)")
    x.add_argument("ids", nargs="*", help="forget: the snapshot IDs")
    x.add_argument("--dir", help="serve: the folder, on this machine's second drive, for other machines' backups")
    x.add_argument("--port", type=int, help="serve: the port (default 8484)")
    x.add_argument("--raw", action="store_true", help=argparse.SUPPRESS)  # `key`: only `box backup to` over SSH
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_backup)
    x = s.add_parser("drives", help="every drive of this machine: how it is doing, what it is used for (box help drives)")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_drives)
    x = s.add_parser("record", help="everything about each machine and laptop, kept on every machine, for the day "
                     "one doesn't come back: hardware, drives, startup, network, how to get in, servers, backups "
                     "(box help records)")
    x.add_argument("name", nargs="?", help="a machine or laptop; `all` for everything; `laptops`")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_record)
    x = s.add_parser("laptop", help="your laptops in the machine records: setup prints the prompt for the laptop's "
                     "own agent; report saves what it sends (box help records)")
    x.add_argument("op", nargs="?", default="list", choices=["setup", "report", "list"])
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_laptop)
    x = s.add_parser("reboot", help="show the next reboot, or (owner) hold automatic reboots temporarily")
    x.add_argument("op", nargs="?", choices=["status", "hold", "resume", "off"])
    x.add_argument("--until", help='local end time, "YYYY-MM-DD HH:MM"')
    x.add_argument("--hours", type=float, help="or: hold for this many hours (default 24)")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_reboot)
    x = s.add_parser("power", help="(owner) every machine, on or off, and whether it can be turned on remotely")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_power)
    x = s.add_parser("wake", help="(owner) turn a machine on over the network, then wait until it's back")
    x.add_argument("name", type=str.lower)
    x.add_argument("--wait", type=int, default=300, help="seconds to wait for it (default 300)")
    x.add_argument("--no-wait", action="store_true", help="send the wake signal and return")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_wake)
    x = s.add_parser("maintenance", help="(owner) planned work on this machine: the others stay quiet about it")
    x.add_argument("op", nargs="?", choices=["status", "on", "off"])
    x.add_argument("--machine", type=str.lower,
                   help="another machine (one that can't say so itself, e.g. being reinstalled); default this one")
    x.add_argument("--hours", type=float,
                   help="on: exactly this long, up to 336 (default: 24, or earlier once it's back and stable)")
    x.add_argument("--why", help='on: what the work is, e.g. "new disk"')
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_maintenance)
    x = s.add_parser("shutdown", help="(owner) turn a machine off cleanly; shows what runs there first and asks")
    x.add_argument("name", type=str.lower)
    x.add_argument("--yes", action="store_true", help="agents: only after the person said yes to the list")
    x.add_argument("--force", action="store_true",
                   help="turn off even when no machine that's on could be told to leave it off")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_shutdown)
    x = s.add_parser("tune", help="how efficient the machine itself is (kernel, memory, disk, network); read-only")
    x.add_argument("op", nargs="?", help="shell (speed up your shell start) | disable|enable NAME (owner only)")
    x.add_argument("unit", nargs="?")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_tune)
    x = s.add_parser("setup", help="guided setup in a terminal: git identity, GitHub, AI sign-ins (--check: what's missing)")
    x.add_argument("--check", action="store_true")
    x.set_defaults(fn=cmd_setup)
    s.add_parser("agents", help="the coding agents installed here, and whether you're signed in to each").set_defaults(fn=cmd_agents)
    x = s.add_parser("updates", help="installed coding agent versions (they update every night)")
    x.add_argument("action", nargs="?", choices=["status"])
    x.set_defaults(fn=cmd_updates)
    x = s.add_parser("t3", description="For tell, send the private return address on the first line of standard input "
                                      "and your update on the following lines.")
    x.add_argument("action", nargs="?", default="start",
                   choices=["start", "pair", "phone", "app-link", "status", "stop", "logs", "versions", "tell"])
    x.add_argument("--prompt", action="store_true", help="app-link: print the setup steps for an agent on the laptop")
    x.add_argument("--all", action="store_true", help="app-link: a link from every treehouse machine you have an account on")
    x.add_argument("--empty", action="store_true", help="start: begin again without the threads T3 had, when they are gone for good")
    x.add_argument("--hours", type=int, help="phone: how long the code works (1 to 24, default 24)")
    x.add_argument("--on", metavar="MACHINE", help="phone: your T3 on that machine (default: your home machine)")
    x.add_argument("--json", action="store_true",
                   help="versions, phone, tell, or app-link --all: as JSON (links and per-machine problems)")
    x.set_defaults(fn=cmd_t3)
    s.add_parser("welcome", help="the first-time welcome text for this account").set_defaults(fn=cmd_welcome)
    x = s.add_parser("install", help="install packages (nixpkgs) for you on this machine; no sudo or approval")
    x.add_argument("packages", nargs="*"); x.add_argument("--why", help="what it's for (shown to the owner)")
    x.add_argument("--json", action="store_true")
    x.add_argument("--wait", type=int, help="seconds to wait for the outcome (default 240)")
    x.set_defaults(fn=cmd_install)
    x = s.add_parser("request", help="ask for a system package (install PKG...), anything else, or: status")
    x.add_argument("text", nargs="*"); x.add_argument("--why", help="what it's for (shown to the owner)")
    x.add_argument("--json", action="store_true")
    x.add_argument("--wait", type=int, help="seconds to wait for an install's outcome (default 90)")
    x.set_defaults(fn=cmd_request)
    x = s.add_parser("issue", help="note what about the machine slowed you down, for the owner; on|off for this account")
    x.add_argument("--kind", "-k", default="other", choices=sb.ISSUE_KINDS)
    x.add_argument("text", nargs="+"); x.set_defaults(fn=cmd_issue)
    x = s.add_parser("report-bug", help="a bug in treehouse itself: a public report to the treehouse project (names and keys removed)")
    x.add_argument("text", nargs="*")
    x.add_argument("--log"); x.add_argument("--title")
    x.add_argument("--sign-as", metavar="NAME", help="from now on: say on whose behalf reports are filed (public)")
    x.add_argument("--dry-run", action="store_true"); x.add_argument("--send", action="store_true")
    x.set_defaults(fn=cmd_report_bug)
    x = s.add_parser("issues", help="what this account's agents noted with box issue")
    x.add_argument("--days", type=int, default=14)
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_issues)
    x = s.add_parser("swarm", add_help=False, help="the hackathon swarm harness, when installed (box help hackathon)")
    x.add_argument("rest", nargs=argparse.REMAINDER); x.set_defaults(fn=cmd_swarm)
    x = s.add_parser("team", add_help=False, help="team mode: a shared board, tasks and hand-offs for a team's agents (box team -h)")
    x.add_argument("rest", nargs=argparse.REMAINDER); x.set_defaults(fn=cmd_team)
    s.add_parser("_init-home").set_defaults(fn=cmd_init_home)
    x = s.add_parser("_fed-user"); x.add_argument("action"); x.set_defaults(fn=cmd_fed_user)
    x = s.add_parser("projects", help="projects kept on all your machines: ls, everywhere NAME on|off, sync (--json)")
    x.add_argument("op", nargs="?", default="ls", choices=["ls", "everywhere", "sync", "keep"])
    x.add_argument("name", nargs="?"); x.add_argument("state", nargs="?")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_projects)
    s.add_parser("_projects-sync").set_defaults(fn=cmd_projects_sync)  # the janitor tick, as this person
    s.add_parser("_projects-here").set_defaults(fn=cmd_projects_here)  # another of your machines, over SSH
    x = s.add_parser("me", help="your agent history on all your machines, kept forever: stats, search WORDS, chats [WORDS], "
                     "prompts [WORDS], show CHAT, sql QUERY, "
                     "ingest, pull, hidden (which secrets were hidden, never their value), clean (hide them in what was saved "
                     "before; --check tries it), move (copy your own files in ~/me to the main machine), "
                     "share (picked chats as files for somebody else), private; import and kit are for laptops (box laptop setup) (~/me/AGENTS.md)")
    x.add_argument("op", nargs="?", default="stats", choices=["stats", "search", "chats", "prompts", "show", "sql", "ingest", "pull", "import", "kit", "hidden", "clean", "move", "share", "private"])
    x.add_argument("args", nargs="*"); x.add_argument("--limit", type=int, default=20)
    x.add_argument("--thinking", action="store_true", help="search: include the agents' reasoning")
    x.add_argument("--check", action="store_true", help="clean: only try it on a copy and compare; move: only say what it would copy")
    x.add_argument("--links", action="store_true", help="move: copy links that point outside ~/me as they are")
    x.add_argument("--account", default="", help="move: the account on the main machine, when you have two")
    x.add_argument("--again", action="store_true", help="move: copy everything once more, into another new folder")
    x.add_argument("--compare", action="store_true", help="move: are the originals and the copy the same now? Changes nothing")
    x.add_argument("--agents", action="store_true", help="chats: also the ones your agents started")
    x.add_argument("--page", type=int, default=0, help="chats, prompts, show: which page (show: all of them without it)")
    x.add_argument("--full", action="store_true", help="show: also every note and step between the prompts and the answers")
    x.add_argument("--project", action="append", help="share, private: a project folder or its name; chats, prompts: only this project")
    x.add_argument("--days", type=float, help="share: list the sessions of the last N days")
    x.add_argument("--search", help="share: list the sessions where these words stand")
    x.add_argument("--with-commands", action="store_true", help="share: with the commands the agent ran, cleaned; never their output")
    x.add_argument("--with-thinking", action="store_true", help="share: with the agents' reasoning")
    x.add_argument("--with-quotes", action="store_true", help="share: with code blocks, tables and pasted text, which are mostly left out")
    x.add_argument("--one-file", action="store_true", help="share: all chats in one file, not one file each")
    x.add_argument("--yes", metavar="DRAFT", help="share: the person saw the preview of this draft and said yes; never decide that for them")
    x.add_argument("--drop", metavar="DRAFT", help="share: delete this draft, or its files if it was ready")
    x.add_argument("--word", action="append", help="private: a name or word that never leaves"); x.add_argument("--off", action="store_true")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_me)
    s.add_parser("_me-key").set_defaults(fn=cmd_me_key)
    s.add_parser("_me-private").set_defaults(fn=cmd_me_private_peer)
    x = s.add_parser("_me-move"); x.add_argument("op"); x.add_argument("arg", nargs="?", default="")  # another of your machines
    x.set_defaults(fn=cmd_me_move)
    s.add_parser("_me-tick").set_defaults(fn=cmd_me_tick)  # the janitor tick, as this person
    x = s.add_parser("telemetry", help="what this machine was doing, minute by minute: summary (default), patterns, "
                     "sql QUERY, pull, usage, info (box help telemetry)")
    x.add_argument("op", nargs="?", default="summary", choices=["summary", "patterns", "sql", "pull", "usage", "info"])
    x.add_argument("args", nargs="*"); x.add_argument("--hours", type=int, default=24)
    x.add_argument("--days", type=int, default=14); x.add_argument("--box")
    x.add_argument("--fleet", action="store_true", help="read ~/me/telemetry.db (every machine, after pull)")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_telemetry)
    x = s.add_parser("_telemetry-export"); x.add_argument("--since", type=float, default=0)
    x.add_argument("--raw-since", type=float); x.set_defaults(fn=cmd_telemetry_export)  # another machine, over SSH
    x = s.add_parser("_me-export"); x.add_argument("--since", type=float, default=0)
    x.add_argument("--parts", action="store_true")
    x.set_defaults(fn=cmd_me_export)  # another of your machines, over SSH
    x = s.add_parser("_portal"); x.add_argument("action"); x.add_argument("key", nargs="?")
    x.add_argument("arg", nargs="?"); x.set_defaults(fn=cmd_portal)
    x = s.add_parser("invite", help="(owner) create a friend's account and a message to send them")
    x.add_argument("--note", help="who it's for, e.g. 'Sam from work'"); x.add_argument("--days", type=int)
    x.add_argument("--tailscale", action="store_true"); x.add_argument("--json", action="store_true")
    x.add_argument("--email", help="the friend's email (required when the machine uses Cloudflare Access)")
    x.add_argument("--username", help="the new account's name (default: picked for you)")
    x.add_argument("--no-create", action="store_true",
                   help="make an expiring, one-use link so the friend can create the account later")
    x.set_defaults(fn=cmd_invite)
    x = s.add_parser("friends", help="(owner) list, remove, suspend/resume friends; emails, invites, requests, issues, update")
    x.add_argument("action", nargs="?", default="list",
                   choices=["list", "remove", "suspend", "resume", "email", "access", "requests", "issues",
                            "update", "boxes", "invites", "relink"])
    x.add_argument("args", nargs="*"); x.add_argument("--archive", action="store_true")
    x.add_argument("--days", type=int, default=7); x.add_argument("--json", action="store_true")
    x.add_argument("--all", action="store_true"); x.add_argument("--why", help="decline: the reason they see")
    x.set_defaults(fn=cmd_friends)
    x = s.add_parser("skills", help="extra abilities for agents: ls, show NAME, add NAME, rm NAME; repo OWNER/NAME|off|sync|wait|follower "
                                    "(your own GitHub skills repo on every machine and your laptop); (owner) share DIR, unshare NAME")
    x.add_argument("action", nargs="?", default="ls", choices=["ls", "show", "add", "rm", "share", "unshare", "repo"])
    x.add_argument("name", nargs="?"); x.add_argument("--json", action="store_true")
    x.add_argument("--here", action="store_true", help="repo: this machine only (not your other machines)")
    x.add_argument("--since", help="repo wait: return once this machine's copy is at another commit")
    x.add_argument("--timeout", type=int, help="repo wait: give up after this many seconds (default 25 minutes)")
    x.set_defaults(fn=lambda a: cmd_skills_repo(a) if a.action == "repo" else
                   (a.action != "ls" and not a.name and sys.exit(f"box skills {a.action}: which skill?")) or cmd_skills(a))
    x = s.add_parser("crash", help="crashes in treehouse itself and the agent thread that fixes them: list, agent "
                                   "PROVIDER MODEL|default, on, off, test")
    x.add_argument("op", nargs="?", default="list", choices=["list", "agent", "on", "off", "test", "rules"])
    x.add_argument("args", nargs="*"); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_crash)
    x = s.add_parser("news", help="what the installed version changed, and the steps an update still needs: [STEP] says how")
    x.add_argument("step", nargs="?", help="a step's name, or the code of its problem")
    x.add_argument("--check", action="store_true", help="have the machine look again now whether each step is done")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_news)
    x = s.add_parser("problems", help="(owner) problems on the machines and the agent threads fixing them: list, on, off, "
                                      "start KEY, done KEY, ask KEY, standby [NAME|off], stewards [on|off]")
    x.add_argument("op", nargs="?", default="list", choices=["list", "on", "off", "start", "done", "ask", "standby", "stewards"])
    x.add_argument("key", nargs="?"); x.add_argument("text", nargs="*")
    x.add_argument("--result", choices=["fixed", "nothing", "not-ours", "needs-owner"], help="done: how it ended")
    x.add_argument("--here", action="store_true", help="on, off: this machine only")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_problems)
    x = s.add_parser("router", help="subscription usage, smart routing choices, and thread successor: status, on, off, "
                                    "successor on|off, prefer|reserve|never|default NAME, why THREAD, continue THREAD")
    x.add_argument("op", nargs="?", default="status",
                   choices=["status", "on", "off", "successor", "prefer", "reserve", "never", "default",
                            "why", "continue", "refresh"])
    x.add_argument("arg", nargs="?")
    x.add_argument("--mode", choices=["pickup", "same-thread"],
                   help="successor: lean /pickup new thread (default) or in-place same-thread switch")
    x.add_argument("--same-thread", action="store_true",
                   help="continue: switch the thread in place instead of starting a lean /pickup thread")
    x.add_argument("--new-thread", action="store_true",
                   help="continue: start a lean /pickup thread (the default)")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_router)
    s.add_parser("_router-tick").set_defaults(fn=cmd_router_tick)
    x = s.add_parser("successor", help="main role and personal recovery: status, recovery, restore, watch, on, off, prefer, "
                                       "exclude, allow, setup, witness, test, take")
    x.add_argument("op", nargs="?", default="status",
                   choices=["status", "setup", "watch", "on", "active", "off", "prefer", "exclude", "allow",
                            "witness", "test", "take", "restore", "recovery"])
    x.add_argument("arg", nargs="?")
    x.add_argument("--witness", help="setup: the address of a referee you run yourself (default: Cloudflare)")
    x.add_argument("--i-switched-it-off", action="store_true",
                   help="take: confirm the old main machine is switched off before manual takeover")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_successor)
    x = s.add_parser("copies", help="(owner) T3 history on a standby: status, enable MAIN, refresh, disable, fetch, check, rehearse or recover MACHINE")
    x.add_argument("op", nargs="?", default="status", choices=["status", "enable", "refresh", "disable", "fetch", "check", "rehearse", "recover", "recover-older", "recover-previous", "export"])
    x.add_argument("machine", nargs="?")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_copies)
    x = s.add_parser("telegram", help="your agent and alerts on your phone: status, link, test, notify LEVEL, unlink, pin "
                                      "reset; (owner) setup, off")
    x.add_argument("op", nargs="?", choices=TG_OPS); x.add_argument("level", nargs="?")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_telegram)
    x = s.add_parser("login", help="the dashboard's logins: claude, codex, gh, antigravity, t3connect (lists them "
                                   "without one)")
    x.add_argument("key", nargs="?", choices=LOGIN_KEYS)
    x.add_argument("--code", action="store_true", help="send the code the sign-in page showed (read from stdin)")
    x.add_argument("--check", action="store_true", help="has it finished?")
    x.add_argument("--fix", action="store_true", help="claude: when `claude` starts a copy that doesn't use the shared sign-in, "
                                                      "start the machine's own instead (also with --on MACHINE)")
    x.add_argument("--console", action="store_true", help="claude: an Anthropic Console (API billing) account")
    x.add_argument("--other-boxes", action="store_true", help="codex/t3connect: log in on your other machines too")
    x.add_argument("--on", metavar="MACHINE", help="claude/codex/antigravity: start or check sign-in there, "
                                                   "keeping its subscription group (shared by default)")
    x.add_argument("--logout", action="store_true", help="claude/codex/antigravity: sign out here (or --on MACHINE), "
                                                         "to sign in with a different account")
    x.add_argument("--share-with", metavar="all|none|MACHINE",
                   help="claude/codex/antigravity: which subscription this machine (or --on MACHINE) uses: all = the "
                        "shared one, none = its own, MACHINE = the same as that machine; the sign-in is copied now")
    x.add_argument("--machines", action="store_true",
                   help="claude/codex/antigravity: which machines share which subscription")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_login)
    x = s.add_parser("teammates", help="let a teammate's agents work in your T3: ls, allow NAME --access LEVEL, "
                                       "stop NAME")
    x.add_argument("op", nargs="?", choices=["ls", "allow", "stop"]); x.add_argument("name", nargs="?")
    x.add_argument("--access", default="approval-required", choices=["read-only", "approval-required", "full-access"])
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_teammates)
    x = s.add_parser("ssh-key", help="add a public key the user gave you to this account: box ssh-key add < key.pub")
    x.add_argument("op", choices=["add"]); x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_ssh_key)
    x = s.add_parser("help", help="details for agents: box help <topic>")
    x.add_argument("topic", nargs="?"); x.set_defaults(fn=cmd_help)
    s.add_parser("_pass").set_defaults(fn=cmd_pass)
    s.add_parser("_cache-pass").set_defaults(fn=cmd_cache_pass)
    s.add_parser("_drives-pass").set_defaults(fn=cmd_drives_pass)   # sharedbox-drives.timer, as each account
    s.add_parser("_scratch-pass").set_defaults(fn=cmd_scratch_pass)  # the janitor tick, as each account
    s.add_parser("_weekly-clean").set_defaults(fn=cmd_weekly_clean)
    s.add_parser("_t3-wake").set_defaults(fn=cmd_t3_wake)  # older janitors, for a T3 that isn't running
    s.add_parser("_busy").set_defaults(fn=cmd_busy)
    s.add_parser("_t3-guard").set_defaults(fn=cmd_t3_guard)
    s.add_parser("_t3-tick").set_defaults(fn=cmd_t3_tick)
    s.add_parser("_agent-check").set_defaults(fn=cmd_agent_check, json=True, quiet=True)  # the janitor, after an update
    x = s.add_parser("check", help="try what agents need, as this account: every tool, Node, a browser with a click, T3, a "
                                   "private screen (box help problems)")
    x.add_argument("--json", action="store_true"); x.set_defaults(fn=cmd_agent_check, quiet=False)
    s.add_parser("_machine-trouble").set_defaults(fn=cmd_machine_trouble)  # root, right after a recovery alert  # the janitor tick, as each account: versions, sleep
    s.add_parser("_sync-rules").set_defaults(fn=cmd_sync_rules)
    s.add_parser("_auto-issues").set_defaults(fn=lambda a: auto_issues())  # silent; for agent hooks
    import sbmsg  # noqa: E402
    sbmsg.add_parsers(s, sb, CFG, ME.pw_name, HOME, lambda req, wait=30: shared_request(req, wait))
    import sbwhere  # noqa: E402
    sbwhere.add_parsers(s, sb, CFG, ME.pw_name, lambda req: shared_request(req, 30))
    import sbscreen  # noqa: E402
    sbscreen.add_parsers(s, sb, CFG, HOME)
    # ---- multi-box (lib/sbmulti.py): `box boxes`, `box run --anywhere` ----
    import sbmulti  # noqa: E402
    sbmulti.add_parsers(s, sb, CFG, ME.pw_name, HOME, os.path.abspath(sys.argv[0]), main_fn=machines_main,
                        roles_fn=machines_roles, record_fn=cmd_record, join_fn=machines_join)
    import sbbalance  # noqa: E402  (`box pick`)
    sbbalance.add_parsers(s, sb, CFG, ME.pw_name, HOME)
    import sbplace  # noqa: E402  (`box balance`, the hook that places new sessions)
    sbplace.add_parsers(s, sb, CFG, ME.pw_name, HOME, projects_remote)
    import sbpause  # noqa: E402  (`box paused`: delegates that wait for a usage limit)
    sbpause.add_parsers(s, sb, CFG, ME.pw_name, HOME)
    import sbworkspace  # noqa: E402  (a project's database and app on another machine)
    sbworkspace.add_parsers(s, sb, CFG, ME.pw_name, HOME, projects_t3_add)
    import sbroute  # noqa: E402
    sbroute.add_parsers(s, CFG, HOME)
    import sbsuite  # noqa: E402
    sbsuite.add_parsers(s, HOME)
    # ---- end multi-box ----
    # `box -h` lists the main commands only; `box help commands` has the rest (internal `_` ones never show)
    p.cmd_helps = {c.dest: c.help for c in s._choices_actions}
    s._choices_actions = [s._ChoicesPseudoAction(k, (), v) for k, v in MAIN_COMMANDS if k in s.choices]
    return p


def main():
    sbcrash.crash_hook("box")
    if sys.argv[1:2] == ["swarm"]:  # pass every argument through untouched (options included)
        return cmd_swarm(argparse.Namespace(rest=sys.argv[2:]))
    if sys.argv[1:2] == ["team"]:  # argparse's REMAINDER drops leading options (--team, -h): hand over raw argv
        return cmd_team(argparse.Namespace(rest=sys.argv[2:]))
    p = build_parser()
    a = p.parse_args()
    if not a.sub:
        a = p.parse_args(["status"])
    a.fn(a)
