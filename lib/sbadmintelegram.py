"""Messages between people, and the machine's Telegram bot (sbtelegram.py)."""

import json
import os
import pwd
import re
import subprocess
import sys
import time

import sbcommon as sb
import sbmsg
import sbtelegram
import sbtgchat
import sbunits
import sbwhere
from sbadmincore import as_user, die, run

TELEGRAM_UNIT = "sharedbox-telegram.service"
CHAT_S = 900  # one agent chat request: sbboxchat.WAIT_S plus a T3 that has to start


def tg_store():
    return sbtelegram.Store(sbtelegram.state_dir(sb))


def tg_ready(cfg):
    info = sb.read_json(sbtelegram.bot_info_path(sb), {}) or {}
    if sbtelegram.read_token(cfg["TELEGRAM_TOKEN_FILE"]) and info.get("ok") and info.get("username"):
        return info["username"]
    return None


def handle_telegram(cfg, name, req):
    """The dashboard's Telegram card: status, a one-time link, notification level, disconnect."""
    op = req.get("op")
    bot = tg_ready(cfg)
    store = tg_store()
    if op == "status":
        return {"ok": True, "ready": bool(bot), "bot": bot or "", **sbtelegram.status(store, name)}
    if op == "pin-reset":  # `box telegram pin reset`: the account's own agent, never the chat
        if not sbtgchat.pin_reset(store, name):
            return {"ok": True, "message": "There is no PIN. /pin in the Telegram chat sets one."}
        sb.log_event("telegram_pin_reset", name)
        return {"ok": True, "message": "The PIN is gone. Send /pin in the Telegram chat to choose a new one."}
    if not bot:
        return {"ok": False, "error": "Telegram isn't set up on this machine yet. The owner adds it on their dashboard."}
    try:
        if op == "link":
            code = sbtelegram.new_code(store, name)
            return {"ok": True, "ready": True, "bot": bot, "url": f"https://t.me/{bot}?start={code}"}
        if op == "unlink":
            if sbtelegram.unlink(store, name):
                sb.log_event("telegram_unlinked", name)
            return {"ok": True, "message": "Telegram disconnected"}
        if op == "notify":
            sbtelegram.set_notify(store, name, req.get("level"))
            return {"ok": True, "message": "Saved."}
        if op == "test":
            link = store.get("links").get(name)
            if not link:
                return {"ok": False, "error": "Telegram isn't connected yet"}
            token = sbtelegram.read_token(cfg["TELEGRAM_TOKEN_FILE"])
            try:
                sbtelegram.http_api(token, timeout=20)("sendMessage", {
                    "chat_id": link["chat"], "text": "Test from treehouse: phone alerts work. Messages for you will "
                                                     "show up here like this one."})
            except Exception as ex:  # noqa: BLE001 - Telegram down, chat blocked: say so instead of a 500
                return {"ok": False, "error": f"Telegram didn't take it ({type(ex).__name__}). If you blocked the bot, "
                                              "Disconnect and Connect Telegram again."}
            return {"ok": True, "message": "Sent. Check Telegram on your phone."}
    except sbmsg.MsgError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "unknown action"}


def telegram_setup(cfg, token, by="root"):
    """Check a bot token with Telegram, store it (root only) and start the bot. Returns a reply dict."""
    token = str(token or "").strip()
    if not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{30,64}", token):
        return {"ok": False, "error": "that doesn't look like a bot token (it looks like 123456789:ABC...)"}
    try:
        me = sbtelegram.http_api(token, timeout=20)("getMe", {})
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"Telegram didn't accept that token ({str(e)[:120]})"}
    path = cfg["TELEGRAM_TOKEN_FILE"]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
        f.write(token + "\n")
    os.replace(tmp, path)
    sbtelegram._save(sbtelegram.bot_info_path(sb), {"username": me.get("username"), "ok": True,
                                                    "checked": int(time.time())}, 0o644)
    sbunits.enable([TELEGRAM_UNIT])
    run(["systemctl", "restart", TELEGRAM_UNIT], check=False)
    sb.log_event("telegram_setup", by, bot=me.get("username"))
    return {"ok": True, "bot": me.get("username"),
            "message": f"Telegram is on: @{me.get('username')}. Everyone can connect it from their page now."}


def telegram_off(cfg, by="root"):
    sbunits.disable([TELEGRAM_UNIT], now=True)
    for p in (cfg["TELEGRAM_TOKEN_FILE"], sbtelegram.bot_info_path(sb)):
        try:
            os.unlink(p)
        except FileNotFoundError:
            pass
    sb.log_event("telegram_off", by)


def cmd_telegram(cfg, a):
    if a.op == "setup":
        if sys.stdin.isatty():
            print("Paste the bot token from @BotFather, then Enter:", file=sys.stderr)
        res = telegram_setup(cfg, sys.stdin.readline())
        if not res.get("ok"):
            die(res["error"])
        print(res["message"])
    elif a.op == "off":
        telegram_off(cfg)
        print("Telegram bot stopped and its token removed (links are kept for when it's back).")
    else:
        bot = tg_ready(cfg)
        links = tg_store().get("links")
        print(f"bot: @{bot}" if bot else "bot: not set up (sharedbox-admin telegram setup)")
        for u, r in sorted(links.items()):
            print(f"  {u:<16} {r.get('handle') or '?':<20} notify {r.get('notify', 'all')}")


def outside(cfg, cmd, user, text="", timeout=300):
    """`sharedbox-admin cmd USER` for the bot, its JSON answer. The bot's own unit can't see home folders or accounts'
    runtime folders (ProtectHome), so systemd runs this one step in a unit of its own; what goes in and comes back goes
    through the pipe, never an argument or the journal."""
    try:
        r = run(["systemd-run", "--quiet", "--pipe", "--wait", "--collect", f"--property=RuntimeMaxSec={timeout}",
                 f"--setenv=PATH={os.environ.get('PATH', '')}", os.path.join(sb.LIB_DIR, "sharedbox-admin"), cmd, user],
                check=False, capture_output=True, text=True, input=text, timeout=timeout + 30)
        got = json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
        return got if isinstance(got, dict) else {}
    except (ValueError, OSError, subprocess.TimeoutExpired):
        return {}


def needs_pin(cfg, user):
    """The owner account and other admin accounts: a T3 of theirs can run anything on the machines, so getting into their
    Telegram must not be enough for it."""
    owner = sb.owner_account(cfg)
    return user in sb.admin_users(cfg) or bool(owner) and owner.pw_name == user or user not in sb.friend_users()


def telegram_gate(cfg, user, session, waiting=False):
    """The bot checks this before it asks; here once more, right before something runs as that person. "" = go on."""
    link = tg_store().get("links").get(user)
    if not link or link["session"] != session or user not in sbmsg.recipients(sb, cfg):
        return "That isn't available for your account."
    if waiting:
        return ""  # observation only, delivery still checks the PIN
    return "Your agent is locked here. Send me a message to unlock it." if sbtgchat.gate(
        tg_store(), user, link.get("chat"), needs_pin(cfg, user), time.time()) else ""


def cmd_telegram_chat(cfg, a):
    print(json.dumps(chat_here(cfg, a.name, sys.stdin.read(200000))))


def chat_here(cfg, user, text):
    """One agent chat request (sbboxchat.py), run as that person."""
    try:
        req = json.loads(text)
        waits = req.get("op") == "wait"  # shows nothing yet: the bot holds the answer back while the chat is locked
        why = telegram_gate(cfg, user, req.pop("session", None), waiting=waits)
        if why:
            return {"ok": False, "error": why}
        pw, owner = pwd.getpwnam(user), sb.owner_account(cfg)
        port, home = sb.owner_site_t3(cfg)
        if home and owner and owner.pw_name == user:  # the T3 the public site opens for them
            if os.path.realpath(home) != home or not os.path.isdir(home) or os.stat(home).st_uid != pw.pw_uid:
                return {"ok": False, "error": "The T3 chosen for the public site isn't set up right, so I can't use it here. "
                                              "Ask your agent in T3 to check it."}
            if home != pw.pw_dir.rstrip("/"):
                req["site"] = [port, home]
        r = as_user(pw, [sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "_portal", "t3-chat"],
                    input_text=json.dumps(req), timeout=CHAT_S)
        return json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except (KeyError, ValueError, OSError, subprocess.TimeoutExpired):
        return {}


def cmd_telegram_phone(cfg, a):
    print(json.dumps(phone_code_here(cfg, a.name, sys.stdin.read(128))))


def phone_code_here(cfg, user, session):
    """`box t3 phone --json` run as that person."""
    why = telegram_gate(cfg, user, session)
    if why:
        return {"error": why}
    try:
        r = as_user(pwd.getpwnam(user), [sys.executable, "-I", os.path.join(sb.LIB_DIR, "box"), "t3", "phone", "--json",
                                         "--hours", str(sbtelegram.PHONE_HOURS)], timeout=300)
        if r.returncode == 0:
            return json.loads(r.stdout)
        why = (r.stderr.strip().splitlines() or [""])[-1]  # box's own words: "box t3 phone: no code from NAME: why"
        if "t3code.service" in why:  # the owner T3 before treehouse runs it
            return {"error": "Your T3 still starts by itself instead of through treehouse, so I can't make a code for it "
                             "yet. Ask your agent here instead: connect the T3 app on my phone."}
        return {"error": why.removeprefix("box t3 phone: ")[:200]} if why.startswith("box t3") else {}
    except (KeyError, ValueError, OSError, subprocess.TimeoutExpired):
        return {}


def cmd_telegram_bot(cfg, a):
    token = sbtelegram.read_token(cfg["TELEGRAM_TOKEN_FILE"])
    if not token:
        die(f"no bot token in {cfg['TELEGRAM_TOKEN_FILE']} (sharedbox-admin telegram setup)")
    api = sbtelegram.http_api(token)

    def members():
        return sbmsg.recipients(sb, cfg)

    def deliver(user, req):
        return handle_msg(user, req, set(members()))
    bot = sbtelegram.Bot(sb, cfg, tg_store(), api, members, deliver, strict=lambda user: needs_pin(cfg, user),
                         phone=lambda user, session: outside(cfg, "telegram-phone", user, session),
                         ask=lambda user, req: outside(cfg, "telegram-chat", user, json.dumps(req), CHAT_S))
    sbtelegram.run(bot, api, sbtelegram.bot_info_path(sb), log=lambda m: print(m, flush=True))


def handle_msg(user, req, recipients):
    """`box msg send|reply`: root files the message, so the sender is the drop file's owner and nobody
    can write into anyone else's inbox."""
    try:
        res = sbmsg.deliver(user, req, recipients)
        try:  # they're away: say so right away, so the sender's agent can tell its human
            rec = sbwhere.load().get(res.get("to")) or {}
            v = sbwhere.view(res["to"], rec, time.time())
            if v.get("status"):
                res["recipient"] = v
                res["message"] += f". {v['name']} set their status: {v['status']}" + (
                    f", until {v['until_text']}" if v.get("until") else "")
        except Exception:  # noqa: BLE001 - the message is delivered either way
            pass
        sb.log_event("msg", user, to=res.get("to"), id=res.get("id"), level=req.get("level"),
                     reply=bool(req.get("reply_to")))
        return res
    except sbmsg.MsgError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        print(f"msg request: {e!r}", file=sys.stderr)
        return {"ok": False, "error": "internal error; ask the owner"}


def handle_presence(user, req):
    """`box where --set/--clear/--name/--private`: people change only their own entry."""
    try:
        return sbwhere.handle(user, req)
    except sbmsg.MsgError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        print(f"presence request: {e!r}", file=sys.stderr)
        return {"ok": False, "error": "internal error; ask the owner"}
