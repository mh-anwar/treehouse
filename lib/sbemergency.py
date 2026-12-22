"""Emergencies when the main machine is dead: one other machine (the standby) can reach the owner's phone by itself.

The Telegram bot runs on the main machine only, so when that one dies nothing else can say so. With EMERGENCY_STANDBY=NAME
(empty = off; `box problems standby NAME`) the main machine's root gives NAME's root a copy of what one message needs:
the bot's token and the owner's chat (CARD, root 0600). The standby only ever sends with it, it never polls, so the bot
on the main machine isn't disturbed. The setting lives on the main machine; it tells the others which machine it is
(PEER_FILE), so any of them can ask the standby.

Phone is used only for something critical the main machine didn't take (lib: sharedbox-recovery deliver_once). One
message per outage: what was said is in LEDGER until it's over. More trouble within an hour is added to the same
message, and "back" is written into it; Telegram makes no sound for either. A message that couldn't leave is kept and
tried again every minute for a few hours. Nothing here ever logs or returns the token.
"""

import hashlib
import os
import re
import time

import sbcommon as sb
import sbtelegram

CARD = "/etc/sharedbox/emergency/telegram.json"      # its folder has a CACHEDIR.TAG: backups leave it out
CACHEDIR_TAG = "Signature: 8a477f597d28d172789f06886806bc55\n"
DIR = os.path.join(sb.STATE_DIR, "recovery")
LEDGER = os.path.join(DIR, "phone.json")            # on the standby: what the owner was told
PEER_FILE = os.path.join(DIR, "standby.json")       # on the others: which machine it is, as the main one said
SENT = os.path.join(DIR, "standby-sent.json")       # on the main machine: which copy went out, who doesn't know yet
FRESH = 86400            # the copy is sent again at least this often
EXPIRES = 30 * 86400     # a copy the main machine stopped renewing (this machine left the group) is deleted
RETRY = 600
TOGETHER = 3600
FORGET = 7 * 86400
QUEUE_FOR = 6 * 3600
TEXT = 900


def valid_card(c):
    return (isinstance(c, dict) and set(c) == {"token", "chat"} and type(c["chat"]) is int
            and bool(re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{30,64}", str(c["token"]))))


def make_card(cfg):
    """The main machine's copy to hand over: {"token", "chat"}, or None when the bot or the owner's phone isn't set up."""
    own = sb.owner_account(cfg)
    link = sbtelegram.Store(sbtelegram.state_dir(sb)).get("links").get(own.pw_name) if own else None
    c = {"token": sbtelegram.read_token(cfg.get("TELEGRAM_TOKEN_FILE") or "/etc/sharedbox/telegram-token"),
         "chat": (link or {}).get("chat")}
    return c if valid_card(c) else None


def digest(card):
    return hashlib.sha256(f"{card['token']}|{card['chat']}".encode()).hexdigest() if card else ""


def standby(cfg, primary):
    """The standby's name as this machine knows it, or ""."""
    name = cfg.get("EMERGENCY_STANDBY") if primary else (sb.read_json(PEER_FILE, {}) or {}).get("name")
    name = str(name or "").strip()
    return name if name in sb.boxes(cfg) else ""


# ---------- the main machine tells the others ----------

def push(cfg, me, ask, now=None, force=False):
    """On the main machine, every minute: tell every machine which one is the standby, and give that one its copy. Does
    nothing when all of them know. ask(peer, op, args) -> dict. Returns {"name", "left": [machines that don't know]}."""
    now = int(now or time.time())
    name = standby(cfg, True)
    name = "" if name == me else name
    st = sb.read_json(SENT, {}) or {}
    if not name and not st and not force:
        if str(cfg.get("EMERGENCY_STANDBY") or "").strip() != "off":
            return {"name": "", "left": []}   # never used; "off" with nothing noted: the note was lost, so tell everyone
    card = make_card(cfg) if name else None
    peers = [m for m in sb.boxes(cfg) if m != me]
    if force or st.get("name") != name or st.get("card") != digest(card):   # force: the owner's command. SENT can be
        # gone (a crash right after it was written), so "off" must not depend on it: a copy would stay behind
        left = peers
    else:
        left = [m for m in st.get("left") or [] if m in peers]
        if name and now - int(st.get("ts") or 0) > FRESH and name not in left:
            left.append(name)
        if left and now - int(st.get("tried") or 0) < RETRY:
            return {"name": name, "left": left}
    if not left:
        return {"name": name, "left": []}
    still = []
    for m in left:
        args = {"name": name}
        if m == name and card:
            args["card"] = card
        if not ask(m, "standby", args).get("ok"):
            still.append(m)
    ts = now if name in left and name not in still else int(st.get("ts") or 0)
    sb.write_json(SENT, {"name": name, "card": digest(card), "ts": ts, "tried": now, "left": still}, mode=0o600)
    return {"name": name, "left": still, "card": bool(card)}


def drop():
    try:
        os.unlink(CARD)
    except OSError:
        pass


def expire(now=None):
    """Every minute on the standby: a copy nobody renews any more goes."""
    try:
        old = (now or time.time()) - os.path.getmtime(CARD) > EXPIRES
    except OSError:
        return
    if old:
        drop()


def take(cfg, me, args):
    """On another machine: what the main one said. Keeps the copy only when this machine is the standby."""
    name, card = str(args.get("name") or ""), args.get("card")
    if name and name not in sb.boxes(cfg):
        return {"ok": False, "error": "unknown machine"}
    if name == me and card is not None:
        if not valid_card(card):
            return {"ok": False, "error": "bad copy"}
        d = os.path.dirname(CARD)
        os.makedirs(d, mode=0o700, exist_ok=True)
        with open(os.path.join(d, "CACHEDIR.TAG"), "w") as f:
            f.write(CACHEDIR_TAG)
        sb.write_json(CARD, card, mode=0o600)
    else:
        drop()
    if name:
        os.makedirs(DIR, exist_ok=True)
        sb.write_json(PEER_FILE, {"name": name}, mode=0o600)
    else:
        try:
            os.unlink(PEER_FILE)
        except OSError:
            pass
    return {"ok": True, "card": name == me and card is not None}


# ---------- the standby's one message ----------

class Phone:
    def __init__(self, card=None, path=None, api=None, now=None):
        self.card = sb.read_json(CARD, None) if card is None else card
        self.path = path or LEDGER
        self.now = int(now or time.time())
        self.api = api or (sbtelegram.http_api(self.card["token"], timeout=20) if valid_card(self.card) else None)

    def _load(self):
        st = sb.read_json(self.path, {}) or {}
        st = {k: st.get(k) if isinstance(st.get(k), dict) else {} for k in ("open", "msgs", "queue")}
        st["msgs"] = {i: m for i, m in st["msgs"].items() if self.now - m["ts"] < FORGET}
        st["open"] = {a: i for a, i in st["open"].items() if i in st["msgs"]}
        return st

    def _locked(self, fn):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with sb.file_lock(self.path + ".lock", wait=60):
            st = self._load()
            try:
                return fn(st)
            finally:
                sb.write_json(self.path, st, mode=0o600)

    def _edit(self, st, mid, text):
        self.api("editMessageText", {"chat_id": self.card["chat"], "message_id": int(mid), "text": text[:4000]})
        st["msgs"][mid]["text"] = text[:4000]

    def _send(self, st, about, text):
        recent = max((i for i, m in st["msgs"].items() if self.now - m["ts"] < TOGETHER and i in st["open"].values()),
                     key=lambda i: st["msgs"][i]["ts"], default="")
        if recent:
            try:
                self._edit(st, recent, st["msgs"][recent]["text"] + "\n\n" + text)
                st["open"][about] = recent
                return
            except RuntimeError:   # deleted on the phone, say: a new message then
                pass
        got = self.api("sendMessage", {"chat_id": self.card["chat"], "text": text})
        mid = str(int((got or {}).get("message_id") or 0))
        st["msgs"][mid] = {"ts": self.now, "text": text}
        st["open"][about] = mid

    def say(self, about, text):
        """Tell the owner about `about` once. ok: said, said before, or kept for the next minute."""
        if not self.api:
            return {"ok": False, "error": "this machine can't reach the owner's phone"}

        def go(st):
            if about in st["open"] or about in st["queue"]:
                return {"ok": True, "sent": False}
            try:
                self._send(st, about, text[:TEXT])
            except RuntimeError as e:    # Telegram said no: trying again won't help
                return {"ok": False, "error": str(e)[:120]}
            except Exception as e:  # noqa: BLE001 - no network just now
                st["queue"][about] = {"ts": self.now, "text": text[:TEXT]}
                return {"ok": True, "sent": False, "queued": type(e).__name__}
            return {"ok": True, "sent": True}
        return self._locked(go)

    def tick(self, back):
        """Every minute on the standby: messages that couldn't leave go now, and what is over (`back`: names) is written
        into its message without a sound."""
        if not self.api or not os.path.exists(self.path):
            return

        def go(st):
            for about, q in list(st["queue"].items()):
                if about in back or self.now - q["ts"] > QUEUE_FOR:
                    del st["queue"][about]
                    continue
                try:
                    self._send(st, about, q["text"])
                except RuntimeError:
                    pass
                except Exception:  # noqa: BLE001 - still no network
                    continue
                del st["queue"][about]
            for about in [a for a in st["open"] if a in back]:
                mid = st["open"].pop(about)
                try:
                    self._edit(st, mid, st["msgs"][mid]["text"] + "\n\n" + f"{about} is back since "
                               + time.strftime("%H:%M", time.localtime(self.now)) + ".")
                except Exception:  # noqa: BLE001 - only a note in an old message
                    pass
        self._locked(go)
