"""Agent chat in the Telegram bot (sbtelegram.py): what a person types goes to an agent in their own T3, the answer comes
back in the chat, and the conversation is a normal T3 thread. sbboxchat.py does the T3 part, as that person.

Only the person's own words get here: a connected private chat. A `box msg` card is information and is never passed on.

A PIN guards it. The owner account (it can run anything on every machine) can't use agent chat or /phone without one;
for friends it's optional. It opens the chat for OPEN_DAYS after the last use; after TRIES wrong ones only
`box telegram pin reset`, run by the account's own agent, helps. Messages with a PIN are deleted at once.

State, in the bot's folder (root only), so that a restart loses nothing:
  pins.json     {user: {salt, hash, wrong, open: {chat, last}}}   scrypt
  chats.json    {chat: {user, thread, project, turn, menu}}       the conversation the next message goes to
  outbox.json   {chat: {user, texts, sending}}                    typed, not in T3 yet
  waiting.json  {thread: {chat, user, after, mine, ...}}          answers still to come (sbboxchat.chat_wait)

T3 can take a minute to wake up and an agent hours to answer, and the bot serves everyone: each chat's outbox and each
conversation waited for has a thread of its own. Nothing here prints what was said.
"""

import hashlib
import hmac
import html
import re
import secrets
import threading
import time

OPEN_DAYS = 7
TRIES = 5
PIN_TTL = 10 * 60
PIN_RE = re.compile(r"\d{4,12}|(?=\S*[^\W\d_])[^\s/]\S{3,31}")
LIMIT = 4000          # Telegram takes 4096 characters
PARTS = 10            # messages for one answer; the rest is in T3
QUICK_S = 15          # an answer that takes longer is announced once
TYPING_S = 15 * 60    # "typing" stops after this; the answer still comes
RETRY_S = 15
UNREACHABLE_S = 600   # T3 not answering for this long while an answer is due: say so, once
HELP = ("Write to me like you would to your agent, and it answers here. It works in your own T3, so you can go on there "
        "too.\n"
        "/new  start a new agent session\n"
        "/threads  go on with an earlier one\n"
        "/project  start one in a project\n"
        "/pin  set or change the PIN for your agent\n"
        "/lock  lock your agent now\n\n")
COMMANDS = [{"command": "new", "description": "Start a new agent session"},
            {"command": "threads", "description": "Go on with an earlier agent session"},
            {"command": "project", "description": "Start one in a project"},
            {"command": "pin", "description": "Set or change your PIN"},
            {"command": "lock", "description": "Lock your agent now"}]
BLOCKED = (f"Your agent is locked here after {TRIES} wrong PINs. To unlock it, tell an agent in T3: "
           "<code>box telegram pin reset</code>. Then choose a new PIN here with /pin.")


def esc(s):
    return html.escape(str(s or ""), quote=False)


def key(s):
    return hashlib.sha256(str(s).encode()).hexdigest()[:16]  # button data is 64 bytes at most


# ---------- the PIN ----------

def pin_hash(pin, salt=None):
    salt = salt or secrets.token_hex(16)  # casefold: a phone's keyboard starts with a capital
    return {"salt": salt, "hash": hashlib.scrypt(pin.strip().casefold().encode(), salt=bytes.fromhex(salt),
                                                 n=2 ** 14, r=8, p=1).hex()}


def pin_is(rec, pin):
    return hmac.compare_digest(pin_hash(pin, rec["salt"])["hash"], rec["hash"])


def gate(store, user, chat, strict, now):
    """"" when this chat may reach the person's agent, else what's missing: "set" (a PIN has to be chosen), "enter" or
    "blocked". strict: this account can't go without a PIN."""
    rec = store.get("pins").get(user)
    if not rec:
        return "set" if strict else ""
    if rec.get("wrong", 0) >= TRIES:
        return "blocked"
    o = rec.get("open") or {}
    return "" if (o.get("chat") == chat and o.get("session") and o["session"] == store.session(chat)
                  and now - o.get("last", 0) < OPEN_DAYS * 86400) else "enter"


def pin_reset(store, user):
    with store.edit("pins") as pins:
        return bool(pins.pop(user, None))


# ---------- Markdown to what Telegram shows ----------

def size(s):
    return len(s.encode("utf-16-le")) // 2  # how Telegram counts


def split(text, limit=LIMIT):
    """Pieces of at most `limit`, cut at a blank line, else a line, else a space. A code block that's cut is closed and
    opened again."""
    out, cur, fence = [], [], ""

    def cut():
        nonlocal cur
        at = len(cur)
        if not fence:
            blank = [i for i, ln in enumerate(cur) if not ln.strip() and i > len(cur) // 2]
            at = blank[-1] if blank and not any(ln.lstrip().startswith("```") for ln in cur[blank[-1]:]) else at
        out.append("\n".join(cur[:at] + (["```"] if fence else [])).strip("\n"))
        cur = ([fence] if fence else []) + cur[at:]
    for line in text.replace("\0", "").split("\n"):
        room = limit - size(fence) - 8
        while size(line) > room:  # one endless line
            part = line[:room // 2] if size(line[:room]) > room else line[:room]
            space = part.rfind(" ")
            part = part[:space] if space > len(part) // 2 else part
            if len(cur) > bool(fence):
                cut()
            cur.append(part)
            cut()
            line = line[len(part):].lstrip(" ")
        if size("\n".join(cur + [line])) + 4 > limit:
            cut()
        cur.append(line)
        if line.lstrip().startswith("```"):
            fence = "" if fence else line.strip()
    out.append("\n".join(cur).strip("\n"))
    return [p for p in out if p.strip() and not re.fullmatch(r"\s*```[^\n]*(\n\s*```)?\s*", p)]


def inline(s):
    kept = []

    def keep(markup):
        kept.append(markup)
        return f"\0{len(kept) - 1}\0"
    s = re.sub(r"(`+)(.+?)\1", lambda m: keep(f"<code>{esc(m[2].strip())}</code>"), s)
    s = re.sub(r"!?\[([^\]\n]+)\]\((https?://[^\s)]+)\)",
               lambda m: keep(f'<a href="{html.escape(m[2])}">{esc(m[1])}</a>'), s)
    s = re.sub(r"!?\[([^\]\n]+)\]\([^)\s]+\)", r"\1", s)  # a file on the machine: only its name helps on a phone
    s = re.sub(r"https?://[^\s<>\0]+", lambda m: keep(esc(m[0])), s)
    s = esc(s)
    s = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*|(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", lambda m: f"<b>{m[1] or m[2]}</b>", s)
    s = re.sub(r"(?<![\w*])\*(?=[^\s*])([^*]+?)(?<=\S)\*(?![\w*])|(?<!\w)_(?=[^\s_])([^_]+?)(?<=\S)_(?!\w)",
               lambda m: f"<i>{m[1] or m[2]}</i>", s)
    s = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", s)
    while "\0" in s:
        s = re.sub(r"\0(\d+)\0", lambda m: kept[int(m[1])], s)
    return s


def to_html(text):
    """One piece of an agent's Markdown as Telegram's HTML. Whatever it still gets wrong, Telegram refuses, and the piece
    goes out as plain text (Chat.post)."""
    out, code, table = [], None, []

    def end_table():
        if table:
            out.append("<pre>" + esc("\n".join(table)) + "</pre>")
            table.clear()
    for line in text.split("\n"):
        s = line.strip()
        if s.startswith("```"):
            end_table()
            if code is None:
                code = []
                lang = re.match(r"[\w+#-]*", s.strip("`").strip())[0]
            else:
                body = esc("\n".join(code))
                out.append(f'<pre><code class="language-{lang}">{body}</code></pre>' if lang else f"<pre>{body}</pre>")
                code = None
        elif code is not None:
            code.append(line)
        elif s.startswith("|") and s.endswith("|") and len(s) > 1:
            if not re.fullmatch(r"[|:\-\s]+", s):
                table.append(s.strip("| ").replace("**", "").replace("`", ""))
        else:
            end_table()
            head = re.match(r"#{1,6}\s+(.+?)\s*#*$", s)
            item = re.match(r"(\s*)[-*+]\s+(?:\[([ xX])\]\s+)?(.*)", line)
            if head:
                out.append(f"<b>{inline(head[1].replace('**', ''))}</b>")
            elif re.fullmatch(r"([-*_])(\s*\1){2,}", s):
                out.append("")
            elif item:
                done = {"x": "(done) ", "X": "(done) ", " ": "(open) "}.get(item[2], "")
                out.append(f"{item[1]}• {done}{inline(item[3])}")
            elif s.startswith(">"):
                out.append(f"<blockquote>{inline(s.lstrip('> '))}</blockquote>")
            else:
                out.append(inline(line))
    end_table()
    if code:
        out.append(f"<pre>{esc(chr(10).join(code))}</pre>")
    return re.sub(r"</blockquote>\n<blockquote>", "\n", "\n".join(out))


# ---------- the chat ----------

class Chat:
    """`ask(user, req)` runs one sbboxchat request as that person and returns its answer (slow); `strict(user)`: this
    account needs a PIN."""

    def __init__(self, bot, ask, strict):
        self.bot, self.store, self.ask, self.strict, self.now = bot, bot.store, ask, strict, bot.now
        self.busy, self.lock = set(), threading.Lock()
        self.sleep = time.sleep

    def send(self, chat, text, markup=None, **kw):
        return self.bot.send(chat, text, markup, **kw)

    # -- the PIN --
    def allowed(self, chat, user, then=""):
        """May this chat reach the person's agent now? If not, asks for the PIN; `then` is done once it's right."""
        why = gate(self.store, user, chat, self.strict(user), self.now())
        if not why:
            with self.store.edit("pins") as pins:
                if user in pins:
                    pins[user]["open"]["last"] = int(self.now())
        elif why == "blocked":
            self.send(chat, BLOCKED)
        elif why == "set":
            self.step(chat, "new", "Your account can run anything on every machine, so your agent needs a PIN here. "
                                   "Choose one: 4 to 12 digits, or a word. I delete your message right away.", then=then)
        else:
            self.step(chat, "enter", "Your agent is locked. What's your PIN?", then=then)
        return not why

    def step(self, chat, step, text, **kw):
        with self.store.edit("pending") as pend:
            pend[str(chat)] = {"session": self.store.session(chat), "pin": step, "exp": int(self.now() + PIN_TTL), **kw}
        self.send(chat, text)

    def on_pin(self, chat, user, p, text, message):
        """The answer to a PIN question. Whatever it is, it leaves the chat first."""
        try:
            self.bot.api("deleteMessage", {"chat_id": chat, "message_id": message})
        except Exception:  # noqa: BLE001 - the person can still do it
            self.send(chat, "I couldn't delete your message with the PIN. Delete it yourself, please.")
        step, then, pin = p["pin"], p.get("then", ""), text.strip()
        if self.bot.user_of(chat) != user or p.get("session") != self.store.session(chat) or p.get("exp", 0) <= self.now():
            return self.send(chat, "That took too long, so I didn't use it. Start again with /pin, or send your message "
                                   "again.")
        if step in ("enter", "old"):
            with self.store.edit("pins") as pins:
                rec = pins.get(user)
                ok = bool(rec) and rec.get("wrong", 0) < TRIES and pin_is(rec, pin)
                if rec:
                    rec["wrong"] = 0 if ok else rec.get("wrong", 0) + 1
                    if ok:
                        rec["open"] = {"session": p["session"], "chat": chat, "last": int(self.now())}
                left = TRIES - rec["wrong"] if rec else 0
            if not rec:
                return self.send(chat, "There is no PIN any more. Send /pin to choose one.")
            if not ok and left <= 0:
                self.bot.sb.log_event("telegram_pin_blocked", user)
                return self.send(chat, BLOCKED)
            if not ok:
                return self.step(chat, step, f"That's not it. {left} {'try' if left == 1 else 'tries'} left.", then=then)
            if step == "old":
                return self.step(chat, "new", "Now the new one: 4 to 12 digits, or a word.")
        elif step == "new":
            if not PIN_RE.fullmatch(pin):
                return self.step(chat, "new", "That doesn't work as a PIN. Use 4 to 12 digits, or one word with at least 4 "
                                              "letters.", then=then)
            return self.step(chat, "again", "Once more, to be sure.", then=then, **pin_hash(pin))
        else:
            if not pin_is(p, pin):
                return self.step(chat, "new", "Those two weren't the same. Choose your PIN again.", then=then)
            with self.store.edit("pins") as pins:
                pins[user] = {"uid": self.store.uid(user), "salt": p["salt"], "hash": p["hash"], "wrong": 0,
                              "open": {"session": p["session"], "chat": chat, "last": int(self.now())}}
            self.bot.sb.log_event("telegram_pin_set", user)
        self.send(chat, ("Your PIN is set." if step == "again" else "Unlocked.")
                  + f" It stays open until you haven't used it for {OPEN_DAYS} days. /lock locks it now.")
        self.resume(user)  # answers that came while it was locked
        return self.bot.on_text(chat, {}, then) if then else None

    # -- commands --
    def command(self, chat, user, cmd, arg, message):
        if cmd == "/pin":
            rec = self.store.get("pins").get(user)
            if rec and rec.get("wrong", 0) >= TRIES:
                return self.send(chat, BLOCKED)
            step = "old" if rec else "new"
            if arg:  # typed along with the command
                return self.on_pin(chat, user, {"session": self.store.session(chat), "pin": step, "exp": self.now() + 1}, arg, message)
            return self.step(chat, step, "First your PIN as it is now." if rec else
                             "Choose a PIN: 4 to 12 digits, or a word. I delete your message right away.")
        if cmd == "/lock":
            with self.store.edit("pins") as pins:
                if user in pins:
                    pins[user]["open"] = {}
            return self.send(chat, "Locked. Your next message asks for the PIN." if user in self.store.get("pins") else
                             "There is no PIN yet, so there is nothing to lock. Send /pin to choose one.")
        if not self.allowed(chat, user, cmd):
            return None
        if cmd == "/new":
            self.point(chat, user)
            return self.send(chat, "New agent session. What should your agent do?")
        return self.run(("menu", chat), self.menu, chat, user, self.store.session(chat), "threads" if cmd == "/threads" else "projects")

    def point(self, chat, user, **to):
        """The conversation (or project) the chat's next message goes to; nothing = a new one without a project."""
        with self.store.edit("chats") as chats:
            old = chats.get(str(chat)) or {}
            chats[str(chat)] = {"session": self.store.session(chat), "user": user, "turn": old.get("turn", 0) + 1, **to}

    def here(self, chat, user):
        c = self.store.get("chats").get(str(chat)) or {}
        return c if c.get("user") == user else {}

    def menu(self, chat, user, session, kind):
        if self.bot.user_of(chat) != user or self.store.session(chat) != session:
            return False
        res = self.ask(user, {"session": session, "op": kind})
        if self.bot.user_of(chat) != user or self.store.session(chat) != session:
            return False
        if not res.get("ok"):
            return self.send(chat, esc(res.get("error")))
        got = res.get(kind) or []
        if not got:
            return self.send(chat, "No agent sessions yet. Just write what you need." if kind == "threads" else
                             "No projects in your T3 yet. Just write what you need, or ask your agent to make one.")
        with self.store.edit("chats") as chats:
            c = chats.setdefault(str(chat), {"session": self.store.session(chat), "user": user, "turn": 0})
            c["menu"] = {key(r["id"]): r for r in got}
        rows = [[{"text": (r["title"] + (f" ({r['project']})" if r.get("project") else ""))[:60],
                  "callback_data": f"{kind}:{key(r['id'])}"}] for r in got]
        return self.send(chat, "Which one do you want to go on with?" if kind == "threads" else
                         "Where should the new agent session work? /new starts one without a project.",
                         {"inline_keyboard": rows})

    def on_button(self, chat, user, act, arg):
        """A tap on one of this chat's buttons -> the short note Telegram shows."""
        if not self.allowed(chat, user):
            return "Locked"
        if act == "answer":
            k, _, i = arg.partition(":")
            thread, r = next(((t, r) for t, r in self.store.get("waiting").items()
                              if r.get("chat") == chat and r.get("open") and key(r.get("asked")) == k), ("", None))
            if not r or not i.isdigit() or int(i) >= len(r["options"]):
                return "That question is closed"
            if self.here(chat, user).get("thread") != thread:
                self.point(chat, user, thread=thread)
            self.say(chat, user, r["options"][int(i)])
            return r["options"][int(i)][:190]
        r = (self.here(chat, user).get("menu") or {}).get(arg)
        if not r:
            return "That list is old. Ask for a new one"
        if act == "projects":
            self.point(chat, user, project=r["id"])
            self.send(chat, f"New agent session in <b>{esc(r['title'])}</b>. What should your agent do?")
        else:
            self.run(("menu", chat), self.pick, chat, user, self.store.session(chat), r["id"])
        return ""

    def pick(self, chat, user, session, thread):
        if self.bot.user_of(chat) != user or self.store.session(chat) != session:
            return False
        res = self.ask(user, {"session": session, "op": "open", "thread": thread})
        if self.bot.user_of(chat) != user or self.store.session(chat) != session:
            return False
        if not res.get("ok"):
            return self.send(chat, esc(res.get("error")))
        self.point(chat, user, thread=thread, project=res["project"])
        self.send(chat, f"You're in <b>{esc(res['title'])}</b> now."
                        + (" Your agent is working on it; the answer comes here." if res.get("run")
                           else " It said last:" if res.get("last") else ""))
        if res.get("run"):
            return self.watch(chat, user, res)
        return self.post(chat, res.get("last") or "", most=1, session=session)

    # -- a message to the agent --
    def say(self, chat, user, text, fresh=False):
        with self.store.edit("outbox") as box:
            if (box.get(str(chat)) or {}).get("user") != user:
                box[str(chat)] = {"session": self.store.session(chat), "user": user, "texts": [], "sending": False}
            box[str(chat)]["texts"].append({"fresh": text} if fresh else text)
        self.typing(chat)
        return self.run(("out", chat), self.hand_over, chat)

    def hand_over(self, chat):
        """One message after the other: the second belongs to the conversation the first one starts."""
        box = self.store.get("outbox").get(str(chat))
        if not box:
            return False
        user, c = box["user"], self.here(chat, box["user"])
        if self.bot.user_of(chat) != user or user not in self.bot.members():
            with self.store.edit("outbox") as queued:
                if queued.get(str(chat), {}).get("user") == user:
                    queued.pop(str(chat))
            return False
        if gate(self.store, user, chat, self.strict(user), self.now()):
            return False  # resume only after unlock
        if not self.mark_sending(chat, box["session"]):
            return False
        item = box["texts"][0]
        # Keep the destination with the queued request, even across a restart or a slow previous send.
        target = {} if isinstance(item, dict) else c
        res = self.ask(user, {"session": box["session"], "op": "send", "text": item["fresh"] if isinstance(item, dict) else item,
                              "thread": target.get("thread"), "project": target.get("project")})
        self.sent(chat, box["session"])
        if self.bot.user_of(chat) != user or self.store.session(chat) != box["session"]:
            return False
        if not res.get("ok"):
            self.send(chat, esc(res.get("error") or "That didn't reach your T3. Try again in a minute."))
            return True
        if self.here(chat, user).get("turn", 0) == c.get("turn", 0):  # no /new meanwhile
            self.point(chat, user, thread=res["thread"], project=res["project"])
        self.watch(chat, user, res)
        if res.get("queued"):
            self.send(chat, "Your agent is still busy with the message before this one. Yours is next.")
        return True

    def mark_sending(self, chat, session):
        with self.store.edit("outbox") as box:
            if (box.get(str(chat)) or {}).get("session") != session:
                return False
            box[str(chat)]["sending"] = True
            return True

    def sent(self, chat, session):
        with self.store.edit("outbox") as box:
            rec = box.get(str(chat))
            if rec and rec["session"] == session:
                rec.update(texts=rec["texts"][1:], sending=False)
                if not rec["texts"]:
                    del box[str(chat)]

    # -- its answer --
    def watch(self, chat, user, res):
        with self.store.edit("waiting") as wait:
            r = wait.setdefault(res["thread"], {"after": res["after"], "mine": []})
            r.update(session=self.store.session(chat), chat=chat, user=user, since=int(self.now()), told=False, open=False)
            if res.get("run") and res["run"] not in r["mine"]:
                r["mine"].append(res["run"])
        self.run(("wait", res["thread"]), self.follow, res["thread"])
        self.run(("pulse",), self.pulse)

    def follow(self, thread):
        """One look at what a conversation did next (sbboxchat.chat_wait), passed on. False: nothing left to wait for."""
        r = self.store.get("waiting").get(thread)
        if not r:
            return False
        chat, user = r["chat"], r["user"]
        if self.bot.user_of(chat) != user or user not in self.bot.members():  # disconnected, or suspended
            return self.forget(thread)
        res = self.ask(user, {"session": r["session"], "op": "wait", "thread": thread, "after": r["after"], "mine": r["mine"],
                              "asked": r.get("asked")})
        if self.bot.user_of(chat) != user or self.store.session(chat) != r["session"]:
            return False
        if not res.get("ok"):
            bad = r.get("bad") or int(self.now())
            if self.now() - bad > UNREACHABLE_S and not r.get("told_bad"):
                self.send(chat, "I can't reach your T3 at the moment. I keep trying, and the answer comes when it's back.")
                self.keep(thread, told_bad=True)
            self.keep(thread, bad=bad)
            self.sleep(RETRY_S)
            return True
        if self.bot.user_of(chat) != user:
            return self.forget(thread)
        if (res.get("run") or res.get("asked")) and gate(self.store, user, chat, self.strict(user), self.now()):
            return self.hold(thread, r)
        try:
            self.pass_on(thread, chat, user, r, res)
        except Exception as e:  # noqa: BLE001 - no network: the same answer again in a moment
            if re.search(r"blocked|chat not found|deactivated|Forbidden", str(e)):
                return self.forget(thread)
            self.sleep(RETRY_S)
            return True
        with self.store.edit("waiting") as wait:
            now = wait.get(thread)
            if now and now["session"] == r["session"]:
                now.update(after=max(now["after"], res.get("after", 0)), part=0, bad=0, told_bad=False, held=False,
                           open=bool(now.get("open") and not res.get("run")))
                if res.get("run") in now["mine"]:
                    now["mine"].remove(res["run"])
                if res.get("idle") and now["mine"] == r["mine"]:  # nothing was sent meanwhile
                    del wait[thread]
        return True

    def pass_on(self, thread, chat, user, r, res):
        other = "" if self.here(chat, user).get("thread") == thread else f"<b>{esc(res.get('title'))}</b>\n"
        if res.get("asked"):
            qs = res.get("questions") or []
            options = [o["label"] for o in qs[0]["options"]] if len(qs) == 1 else []
            self.keep(thread, asked=res["asked"], open=len(qs) == 1, options=options)
            if other and len(qs) == 1:  # the next text is the answer, so the chat moves there
                self.point(chat, user, thread=thread, project=res.get("project"))
            text = other + "\n\n".join(
                esc(q["question"]) + "".join(f"\n• {esc(o['label'])}" + (
                    f": {esc(o['about'])}" if o["about"] and o["about"] != o["label"] else "") for o in q["options"])
                for q in qs)
            if not qs:
                text += "Your agent needs your OK for something. Open T3 to look at it and answer."
            elif len(qs) > 1:
                text += "\n\nThese belong together, so answer them in T3."
            rows = [[{"text": o[:60], "callback_data": f"answer:{key(res['asked'])}:{i}"}] for i, o in enumerate(options)]
            self.send(chat, text[:LIMIT], {"inline_keyboard": rows} if rows else None)
        elif res.get("run"):
            if res["status"] == "completed":
                self.post(chat, res["reply"] or "Done.", other, r.get("part", 0), lambda n: self.keep(thread, part=n),
                          session=r["session"])
            elif res["status"] == "failed":
                self.send(chat, other + "Your agent stopped with a problem"
                          + (f": {esc(res['error'])}" if res.get("error") else ".") + "\nSend a message to try again.")
            else:
                self.send(chat, other + "Your agent was stopped before it finished. Send a message to go on.")

    def post(self, chat, text, head="", start=0, done=lambda n: None, most=PARTS, session=None):
        def allowed():
            if session is None:
                return True  # formatting without a live bot
            user = self.bot.user_of(chat)
            return user and self.store.session(chat) == session and not gate(self.store, user, chat, self.strict(user), self.now())

        parts = split(text)
        for n, part in enumerate(parts[:most]):
            if n < start:  # sent before the network went away
                continue
            if not allowed():
                raise PermissionError("Telegram connection changed")
            first = head if n == 0 else ""
            try:
                self.send(chat, first + to_html(part))
            except Exception as e:  # noqa: BLE001
                if "Bad Request" not in str(e) or not allowed():
                    raise
                self.bot.api("sendMessage", {"chat_id": chat, "text": re.sub(r"<[^>]+>", "", first) + part,
                                             "disable_web_page_preview": True})
            done(n + 1)
        if len(parts) > most and allowed():
            self.send(chat, "There is more. Read the rest in T3.")

    def keep(self, thread, **kw):
        with self.store.edit("waiting") as wait:
            if thread in wait:
                wait[thread].update(kw)

    def forget(self, thread):
        with self.store.edit("waiting") as wait:
            wait.pop(thread, None)
        return False

    def hold(self, thread, r):
        """The chat is locked: say once that something waits. The right PIN goes on with it (resume)."""
        if not r.get("held"):
            self.keep(thread, held=True)
            self.send(r["chat"], "Your agent has something for you. Send me any message to unlock it and read it.")
        return False

    # -- running it --
    def run(self, name, step, *args):
        """step(*args) in a thread of its own, again while it returns True; one thread per name."""
        with self.lock:
            if name in self.busy:
                if name[0] != "menu":
                    self.busy.add((*name, "again"))  # it may just be finishing: once more
                return None
            self.busy.add(name)

        def loop():
            while True:
                try:
                    more = step(*args)
                except Exception as e:  # noqa: BLE001 - never a dead worker; the name only, it can hold what was said
                    print(f"telegram: agent chat {name[0]}: {type(e).__name__}", flush=True)
                    self.sleep(RETRY_S)
                    more = name[0] in ("out", "wait")
                with self.lock:
                    if more is not True and (*name, "again") not in self.busy:
                        self.busy.discard(name)
                        return
                    self.busy.discard((*name, "again"))
        t = threading.Thread(target=loop, daemon=True)
        t.start()
        return t

    def resume(self, user=None):
        """After a restart (or an unlock): go on with every message and answer that was under way."""
        for chat, box in self.store.get("outbox").items():
            if user in (None, box["user"]) and self.bot.user_of(int(chat)) == box["user"]:
                if user is None and box.get("sending"):  # it may have arrived: never run it twice
                    self.sent(chat, box["session"])
                    self.send(int(chat), "I was restarted just as your last message went to T3. Look at /threads, and send "
                                         "it again if it isn't there.")
                self.run(("out", int(chat)), self.hand_over, int(chat))
        for thread, r in self.store.get("waiting").items():
            if user in (None, r["user"]):
                self.run(("wait", thread), self.follow, thread)
        self.run(("pulse",), self.pulse)

    def typing(self, chat):
        try:
            self.bot.api("sendChatAction", {"chat_id": chat, "action": "typing"})
        except Exception:  # noqa: BLE001 - only a nicety
            pass

    def pulse(self):
        """Every few seconds while an answer is due: "typing", and once that it takes longer."""
        due = {int(c): None for c in self.store.get("outbox") if self.bot.user_of(int(c))}
        for thread, r in self.store.get("waiting").items():
            if self.bot.user_of(r["chat"]) != r["user"]:
                continue
            took = self.now() - r.get("since", 0)
            if not r.get("mine") or r.get("open") or r.get("held") or took > TYPING_S:
                continue
            due[r["chat"]] = None
            if took > QUICK_S and not r.get("told"):
                self.keep(thread, told=True)
                self.send(r["chat"], "Your agent is working on it. The answer comes here when it's done, also if that "
                                     "takes hours.", disable_notification=True)
        for chat in due:
            self.typing(chat)
        if due:
            self.sleep(4)
        return bool(due)
