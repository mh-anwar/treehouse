"""sharedbox-admin: root-only management of friend accounts.

  sharedbox-admin list
  sharedbox-admin add USER --key 'ssh-ed25519 AAAA...' [--login someone@example.com]
  sharedbox-admin limits USER [KEY=VALUE ...]     e.g. MEMORY_HIGH=8G MEMORY_MAX=9G DISK_BUDGET_GB=40
  sharedbox-admin boost USER [--why TEXT]         raise USER's MemoryMax to BOOST_MEMORY for BOOST_HOURS (rarely needed)
  sharedbox-admin suspend USER | resume USER
  sharedbox-admin kill USER                       stop every process the user has (account stays)
  sharedbox-admin remove USER [--archive]
  sharedbox-admin requests [--done ID]            package/other requests filed with `box request`
  sharedbox-admin issues [--days N] [--user U] [--raw]   what agents logged with `box issue` (all users)
  sharedbox-admin reapply                         rewrite every account's limit drop-ins, owner account too (+ shared-sync)
  sharedbox-admin shared-sync                     shared servers: dirs, slice, SHARED_GROUP membership
  sharedbox-admin shared ls | ACTION NAME ...     act on a shared server as root (same as `box shared`)
  sharedbox-admin telegram setup | status | off   the machine's Telegram bot (setup reads the @BotFather token on stdin)
  sharedbox-admin telegram-bot                    run the bot (sharedbox-telegram.service)
  sharedbox-admin telegram-phone NAME             the bot's /phone: that person's address and one-time code, as JSON
  sharedbox-admin telegram-chat NAME              the bot's agent chat: one request for that person's T3 (JSON on stdin)
  sharedbox-admin invite [--days N] [--note TEXT] [--tailscale] [--email ADDR]   a message to paste to a new
                                                  friend (Cloudflare creates the account and allows --email;
                                                  --no-create offers an email-bound signup link instead)
  sharedbox-admin invite --list | --revoke ID      outstanding invite links
  sharedbox-admin public status                   is the public front door (sharedbox-gate + Cloudflare) set up?
  sharedbox-admin cloudflare setup --hostname box.example.com --owner-email you@example.com [--no-enable]
                                                  one-time Cloudflare Tunnel + Access setup (idempotent)
  sharedbox-admin cloudflare enable | status      start cloudflared + the gate | check everything
  sharedbox-admin cloudflare ssh                  SSH through Cloudflare for friends' laptops (SSH_HOST; idempotent)
  sharedbox-admin cloudflare hooks                GitHub's webhook path past Access (skills repos; idempotent)
  sharedbox-admin access list | add EMAIL [--user NAME] | remove EMAIL   who Cloudflare Access lets in
  sharedbox-admin process-spool                   (run by sharedbox-provision.service)
  sharedbox-admin process-requests                (run by sharedbox-requests.service: `box request`s)
  sharedbox-admin fed-init | fed-key              this machine's roster signing key (made once) | its trust line
  sharedbox-admin fed-trust 'NAME namespaces=... ssh-ed25519 ...'   trust another machine's roster (once per box)
  sharedbox-admin fed-sync [--force]              publish this machine's roster, pull the others', mirror accounts
                                                  (secondary), keys, T3 links (sharedbox-fed.timer, 5 min)
  sharedbox-admin join-start [--name NAME]        this new machine joins the others with the code on stdin
                                                  (lib/sbadminjoin.py; `box machines add NAME` on the main one makes it)
  sharedbox-admin fed-status                      what each machine's roster says and what was done here

Never touches admin accounts, sshd, tailscaled, networking or the firewall.
"""

import argparse
import os
import time

import sbcommon as sb
import sbshared
from sbadmincore import die
from sbadminpublic import cmd_cloudflare, cmd_public
from sbadminaccounts import (
    cmd_access, cmd_add, cmd_boost, cmd_kill, cmd_limits, cmd_list, cmd_reapply, cmd_remove, cmd_resume,
    cmd_shared_sync, cmd_suspend)
from sbadmininvites import cmd_invite
from sbadmintelegram import cmd_telegram, cmd_telegram_bot, cmd_telegram_chat, cmd_telegram_phone
from sbadminrequests import cmd_requests, process_requests
from sbadminfed import fed_init, fed_key, fed_trust
from sbadminmain import cmd_fed_handover, cmd_fed_handover_job, cmd_fed_take_main
from sbadminjoin import cmd_join_run, cmd_join_start
from sbadminsync import fed_status, fed_sync
from sbadminowner import issues_summary
from sbadminspool import cmd_shared, process_spool


def cmd_issues(cfg, a):
    res = issues_summary(a.days, a.user)
    rows = res["raw"]
    if not rows:
        print(f"no agent-reported issues in the last {a.days} days")
        return
    P = sb.printable
    if a.raw:
        for r in rows:
            print(f"{time.strftime('%m-%d %H:%M', time.localtime(r['ts']))}  {r['user']:<10} "
                  f"[{r['kind']}]{' auto' if r.get('auto') else ''} {P(r.get('agent', '?'))}  "
                  f"{P(r['text'])}\n      cwd {P(r.get('cwd', ''))}")
        return
    groups = res["groups"]
    print(f"{len(rows)} issue(s) from {res['users']} user(s), {len(groups)} distinct, "
          f"last {a.days} days (most widespread first):\n")
    for g in groups:
        print(f"{g['count']:>3}x [{g['kind']}]{' auto' if g['auto'] else ''} {P(g['text'])}\n"
              f"      {', '.join(g['users'])} · last {time.strftime('%a %d %b %H:%M', time.localtime(g['last']))}"
              f" · {P(g['agent'])} in {P(g['cwd'])}")
    print("\nraw lines: sharedbox-admin issues --raw   files: ~USER/.sharedbox/issues.jsonl")


def main():
    if os.geteuid() != 0:
        die("must run as root")
    import sbcrash
    sbcrash.crash_hook("sharedbox-admin")
    cfg = sb.load_config()
    p = argparse.ArgumentParser(prog="sharedbox-admin", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("list").set_defaults(fn=cmd_list)
    x = s.add_parser("add"); x.add_argument("user"); x.add_argument("--key", required=True)
    x.add_argument("--login"); x.set_defaults(fn=cmd_add)
    x = s.add_parser("limits"); x.add_argument("user"); x.add_argument("settings", nargs="*")
    x.set_defaults(fn=cmd_limits)
    for n, fn in (("suspend", cmd_suspend), ("resume", cmd_resume), ("kill", cmd_kill)):
        x = s.add_parser(n); x.add_argument("user"); x.set_defaults(fn=fn)
    x = s.add_parser("remove"); x.add_argument("user"); x.add_argument("--archive", action="store_true")
    x.set_defaults(fn=cmd_remove)
    s.add_parser("reapply").set_defaults(fn=cmd_reapply)
    x = s.add_parser("boost"); x.add_argument("user"); x.add_argument("--why"); x.set_defaults(fn=cmd_boost)
    s.add_parser("shared-sync").set_defaults(fn=cmd_shared_sync)
    x = s.add_parser("telegram"); x.add_argument("op", nargs="?", default="status", choices=("setup", "status", "off"))
    x.set_defaults(fn=cmd_telegram)
    s.add_parser("telegram-bot").set_defaults(fn=cmd_telegram_bot)
    x = s.add_parser("telegram-phone"); x.add_argument("name"); x.set_defaults(fn=cmd_telegram_phone)
    x = s.add_parser("telegram-chat"); x.add_argument("name"); x.set_defaults(fn=cmd_telegram_chat)
    x = s.add_parser("shared"); x.add_argument("action", choices=("ls",) + sbshared.ACTIONS)
    x.add_argument("name", nargs="?"); x.add_argument("--port", type=int)
    x.add_argument("-n", "--lines", type=int, default=100)
    x.add_argument("cmd", nargs=argparse.REMAINDER); x.set_defaults(fn=cmd_shared)
    x = s.add_parser("requests"); x.add_argument("--done"); x.set_defaults(fn=cmd_requests)
    x = s.add_parser("issues"); x.add_argument("--days", type=int, default=7); x.add_argument("--user")
    x.add_argument("--raw", action="store_true"); x.set_defaults(fn=cmd_issues)
    x = s.add_parser("invite"); x.add_argument("--days", type=int); x.add_argument("--note")
    x.add_argument("--tailscale", action="store_true", help="the Tailscale invite text even if PUBLIC_URL is set")
    x.add_argument("--list", action="store_true"); x.add_argument("--revoke", metavar="ID")
    x.add_argument("--email", help="the friend's email (required with PUBLIC_MODE=cloudflare)")
    x.add_argument("--username", help="the new account's name (default: picked per AUTO_USERNAMES)")
    x.add_argument("--no-create", action="store_true",
                   help="old style: an invite link and the friend picks a username on a signup form")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=cmd_invite)
    x = s.add_parser("public"); x.add_argument("what", choices=["status"]); x.set_defaults(fn=cmd_public)
    x = s.add_parser("cloudflare")
    x.add_argument("what", choices=["setup", "enable", "status", "ssh", "hooks", "guard"])
    x.add_argument("--take-over", action="store_true",
                   help="enable/guard: start the tunnel connector here even though another machine runs one")
    x.add_argument("--hostname"); x.add_argument("--owner-email", action="append")
    x.add_argument("--no-enable", action="store_true", help="only the Cloudflare side + config; start nothing")
    x.set_defaults(fn=cmd_cloudflare)
    x = s.add_parser("access"); x.add_argument("what", choices=["list", "add", "remove"])
    x.add_argument("email", nargs="?"); x.add_argument("--user", help="add: link EMAIL to this existing account")
    x.set_defaults(fn=cmd_access)
    s.add_parser("process-spool").set_defaults(fn=lambda c, a: process_spool(c))
    s.add_parser("process-requests").set_defaults(fn=lambda c, a: process_requests(c))
    s.add_parser("fed-init").set_defaults(fn=fed_init)
    s.add_parser("fed-key").set_defaults(fn=fed_key)
    x = s.add_parser("fed-trust"); x.add_argument("line"); x.set_defaults(fn=fed_trust)
    x = s.add_parser("fed-sync"); x.add_argument("--force", action="store_true"); x.set_defaults(fn=fed_sync)
    s.add_parser("fed-status").set_defaults(fn=fed_status)
    s.add_parser("join-run").set_defaults(fn=cmd_join_run)  # sharedbox-join.service
    x = s.add_parser("join-start"); x.add_argument("--name"); x.set_defaults(fn=cmd_join_start)
    s.add_parser("fed-take-main").set_defaults(fn=cmd_fed_take_main)  # the job fed_take_main starts
    s.add_parser("fed-handover-job").set_defaults(fn=cmd_fed_handover_job)  # the job machines_main_start starts
    x = s.add_parser("fed-handover", help="hand the main role to another machine (box machines main NAME)")
    x.add_argument("--to", required=True); x.add_argument("--force", action="store_true")
    x.set_defaults(fn=cmd_fed_handover)
    a = p.parse_args()
    a.fn(cfg, a)
