"""AI and GitHub sign-ins: which account each one is, sharing them between machines, signing in and out."""

import contextlib
import datetime
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import sbcommon as sb
import sbconnect
from sbboxcore import (
    CFG, CLAUDE_TOKEN_RE, FED_STATE, HOME, T3_UNIT, UNIT_DIR, fed_nudge, fed_peers, fed_read, fed_send_json, me_box, sctl,
    tail, user_env)
from sbboxagents import (
    AGENTS, GH_HOSTS, PORTAL_LOGINS, SIGNED_OUT, file_version, gh_ok, git_ident, logged_in, nonempty, saved_sign_in)
from sbboxt3 import t3_env, t3_live_env

LOGIN_SOCK = "sblogin"
URL_RE = re.compile(r"https://[^\s\"'<>]+")
DEVICE_CODE_RE = re.compile(r"(?:[Cc]ode:?\s*|^\s*)([A-Z0-9]{4}-[A-Z0-9]{4,6})\s*$", re.M)  # alone, or after
# "code:" / "Code:" (T3 Connect prints "Code: ABCD-EFGH")
PASTE_RE = re.compile(r"[A-Za-z0-9#_.~+/=-]{4,600}")


def t3_connect_on():
    """Is this account's T3 linked to a T3 account (T3 Connect)? T3 keeps the link in its data folder
    (`t3 status` reports the T3 desktop service instead, which friends' accounts don't use)."""
    return os.path.exists(os.path.join(HOME, ".t3", "userdata", "secrets", "cloud-linked-user-id.bin"))


AGY_TOKEN = os.path.join(HOME, ".gemini", "antigravity-cli", "antigravity-oauth-token")
AGY_CHECK = os.path.join(HOME, ".sharedbox", "antigravity-check.json")
AGY_OK_TTL = 600  # a "signed in" answer is re-checked after this many seconds: Google can revoke or expire the grant


#                   without the CLI ever rewriting the token file


def antigravity_ok(fresh=False):
    """Signed in to Antigravity: its token file has something in it, and `antigravity models` doesn't ask to sign in
    (~1 s; when it can't tell, e.g. offline, the file decides). A "signed out" answer is kept for that version of the
    token file (a new sign-in rewrites it); a "signed in" one only for AGY_OK_TTL. fresh=True skips the cache."""
    try:
        st = os.stat(AGY_TOKEN)
    except OSError:
        return False
    if not st.st_size:
        return False
    seen = sb.read_json(AGY_CHECK, {}) or {}
    if not fresh and isinstance(seen, dict) and seen.get("key") == f"{st.st_mtime_ns}:{st.st_size}":
        if not seen.get("ok"):
            return False
        at = seen.get("at")
        if isinstance(at, (int, float)) and 0 <= time.time() - at < AGY_OK_TTL:
            return True
    ok = True
    try:
        r = subprocess.run(["antigravity", "models"], env=dict(user_env(), AGY_CLI_DISABLE_AUTO_UPDATE="true"),
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=20)
        ok = r.returncode == 0 or "sign in" not in (r.stdout + r.stderr).lower()
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:  # the check may have refreshed the token: remember the file as it is now
        st = os.stat(AGY_TOKEN)
        os.makedirs(os.path.dirname(AGY_CHECK), exist_ok=True)
        sb.write_json(AGY_CHECK, {"key": f"{st.st_mtime_ns}:{st.st_size}", "ok": ok, "at": time.time()},
                      mode=0o600)
    except OSError:
        pass
    return ok


# ---------- does a saved sign-in still work? Only the tool can say, so a new sign-in asks it first ----------

ASK_LIMIT = 15  # seconds; no answer in this time (offline) counts as "can't tell"


def _ask(cmd, drop, **env):
    """(exit code, stdout, stderr) of one question to a tool, or None. drop: variables that would answer for another
    sign-in than the saved one (an agent's own token, say)."""
    e = dict({k: v for k, v in user_env().items() if not k.startswith(tuple(drop))}, **env)
    try:
        r = subprocess.run(cmd, env=e, cwd="/", stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           errors="replace", timeout=ASK_LIMIT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.returncode, r.stdout, r.stderr


def _answer(out):
    """The JSON object in a tool's output, or {}."""
    text = out[1] if out else ""
    try:
        d = json.loads(text[text.index("{"):text.rindex("}") + 1])
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def claude_token_dead(token, exe="claude"):
    """exe: the machine's own Claude Code, which reads the token itself."""
    # `claude auth status` calls any token signed in without trying it, so this is one very short real question
    out = _ask([exe, "-p", "Say ok", "--model", "haiku", "--no-session-persistence", "--strict-mcp-config",
                "--setting-sources=", "--tools=", "--output-format", "json"],
               drop=("CLAUDE", "ANTHROPIC"), **({"CLAUDE_CODE_OAUTH_TOKEN": token} if exe == "claude" else {}))
    if out and out[0] and re.search(r"(?im)^\s*not logged in\b", out[1] + "\n" + out[2]):
        return True
    d = _answer(out)
    if d.get("api_error_status") == 401 or d.get("loggedIn") is False or (
            d.get("is_error") and re.search(r"revoked|not logged in|please log in|sign in again", str(d.get("result")), re.I)):
        return True
    return False if d.get("is_error") is False else None


def claude_login_dead():
    status = _answer(_ask(["claude", "auth", "status"], drop=("CLAUDE", "ANTHROPIC"))).get("loggedIn")
    return not status if isinstance(status, bool) else None


@contextlib.contextmanager
def _codex_server(limit):
    """Codex's own server on the saved sign-in: (send, answers), or None when it doesn't start. After `limit` seconds nobody
    listens any more, but it is never killed: it may be saving a sign-in it just renewed. It ends by itself once its input is
    closed, and its answers go to a file, so that it can finish without a reader."""
    env = {k: v for k, v in user_env().items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
    env.update(CODEX_HOME=os.path.dirname(CODEX_AUTH), TREEHOUSE_CODEX_CHECKED="1")   # its launcher would ask us again
    until = time.monotonic() + limit
    with tempfile.TemporaryFile() as out:
        try:
            p = subprocess.Popen(["codex", "app-server"], env=env, cwd="/", stdin=subprocess.PIPE, stdout=out,
                                 stderr=subprocess.DEVNULL, text=True, start_new_session=True)
        except OSError:
            yield None
            return

        def send(*messages):
            for m in messages:
                p.stdin.write(json.dumps(m) + "\n")
            p.stdin.flush()

        def answers():
            at, part = 0, b""
            while True:
                ended = p.poll() is not None    # before the read: what it said last still counts
                new = os.pread(out.fileno(), 1 << 20, at)
                at += len(new)
                *lines, part = (part + new).split(b"\n")
                yield from (_answer((0, line.decode(errors="replace"), "")) for line in lines)
                if not new and (ended or time.monotonic() > until):
                    return
                time.sleep(0 if new else 0.05)
        try:
            up = True
            try:
                send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "treehouse", "version": "1"}}}, {"method": "initialized"})
            except OSError:     # it ended before it listened
                up = False
            yield (send, answers()) if up else None
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                p.stdin.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                p.wait(timeout=2)


def codex_dead():
    """`codex login status` only reads the file. Reading the plan's limits goes to ChatGPT and uses nothing up."""
    with _codex_server(ASK_LIMIT) as server:
        if not server:
            return None
        send, answers = server
        send({"id": 3, "method": "account/read", "params": {"refreshToken": False}})
        for d in answers:
            if d.get("id") not in (2, 3):
                continue
            if d.get("error"):
                said = str(d["error"])
                return True if re.search(r"\b401\b|sign in again|not logged in|refresh[_ ]token.*(?:used|expired|revoked)",
                                         said, re.I) else None
            result = d.get("result")
            if not isinstance(result, dict):
                return None
            if d["id"] == 3:
                if "account" in result and result["account"] is None and result.get("requiresOpenaiAuth") is not False:
                    return True
                if not isinstance(result.get("account"), dict) or result["account"].get("type") != "chatgpt":
                    return None  # API key or another provider: this check only verifies subscriptions
                send({"id": 2, "method": "account/rateLimits/read"})
            else:
                return False if isinstance(result.get("rateLimits"), dict) else None
    return None


def gh_dead():
    out = _ask(["gh", "auth", "status", "--active", "--hostname", "github.com"], drop=("GH_TOKEN", "GITHUB_TOKEN"))
    said = out[1] + out[2] if out and out[0] else ""
    return "HTTP 401" in said or "not logged in" in said


CLAUDE_SHIM = "/usr/local/bin/claude"     # the machine's Claude Code: it hands over the shared token (lib/sharedbox-tools)
CLAUDE_FIRST = os.path.join(HOME, ".local", "bin", "claude")     # what an account's PATH finds before it


def claude_other_copy():
    """The account's own copy of Claude Code, when it runs instead of the machine's and has no sign-in: it doesn't know the
    shared token, so it says "Not logged in" while the token works. "" otherwise."""
    if not nonempty(CLAUDE_TOKEN) or not os.access(CLAUDE_FIRST, os.X_OK) or not os.path.exists(CLAUDE_SHIM) \
            or os.path.realpath(CLAUDE_FIRST) == os.path.realpath(CLAUDE_SHIM):
        return ""
    own = sb.read_json(os.path.join(HOME, ".claude", ".credentials.json"), {}) or {}
    own = own.get("claudeAiOauth") if isinstance(own, dict) else None
    if isinstance(own, dict) and (own.get("accessToken") or own.get("refreshToken")):
        return ""
    return CLAUDE_FIRST


def claude_use_machines():
    """`box login claude --fix`: put the machine's Claude Code in the place of the account's own copy. Only on request, and only
    after the machine's one really answered with the shared token. What was there is kept beside it."""
    os.makedirs(os.path.join(HOME, ".sharedbox"), exist_ok=True)
    with sb.file_lock(os.path.join(HOME, ".sharedbox", "claude-fix.lock")):
        if not claude_other_copy():
            return {"ok": True, "message": "Nothing to do: `claude` here isn't a copy without a sign-in."}
        version = file_version(CLAUDE_TOKEN)
        works = ask_tool("claude")      # asks through the machine's copy while another one is in front of it
        if works is not True:
            return {"ok": False, "error": "The machine's own Claude Code " + ("didn't answer, so nothing was changed. Try again "
                    "later." if works is None else "was refused with the shared sign-in, so nothing was changed. Sign in again: "
                    "box login claude")}
        other = claude_other_copy()
        if not other or file_version(CLAUDE_TOKEN) != version:
            return {"ok": False, "error": "The sign-in changed meanwhile, so nothing was replaced. Try again."}
        kept = tempfile.mkdtemp(prefix="claude.before-treehouse-", dir=os.path.dirname(other))     # a new folder never holds an older one
        moved = os.path.join(kept, "claude")
        try:
            os.rename(other, moved)
            try:
                os.symlink(CLAUDE_SHIM, other)
            except OSError:
                if not os.path.lexists(other):
                    os.rename(moved, other)
                raise
        except OSError as ex:
            if not os.path.lexists(moved):
                os.rmdir(kept)
            return {"ok": False, "error": f"Couldn't replace {other.replace(HOME, '~', 1)}: {ex.strerror}."}
    return {"ok": True, "message": f"`claude` here starts the machine's copy now, which uses the shared sign-in. The one before "
                                   f"is kept: {moved.replace(HOME, '~', 1)}"}


def sign_in_path(key):
    if key == "claude":
        return CLAUDE_TOKEN if nonempty(CLAUDE_TOKEN) else os.path.join(HOME, ".claude", ".credentials.json")
    return CODEX_AUTH if key == "codex" else GH_HOSTS


def sign_in_state(key):
    """No provider calls on a status page, SSH poll or placement. A changed file needs a new check."""
    path = sign_in_path(key)
    version = file_version(path)
    if not version:
        return "missing"
    if not saved_sign_in(path):
        return "rejected"
    seen = sb.read_json(SIGNED_OUT, {}) or {}
    check = (seen.get("verified") or {}).get(path) or {}
    if check.get("version") == version and 0 <= time.time() - check.get("at", 0) < 600 \
            and not (key == "claude" and claude_other_copy()):
        return "verified"
    return "saved"


def ask_tool(key):
    """True for a confirmed sign-in, False for a rejection, None for an inconclusive check. A rejected ChatGPT sign-in is
    only over when no machine sharing it has a newer one."""
    works = _ask_tool(key)
    if works is False and key == "codex" and codex_fetch():
        works = _ask_tool(key)
    if works is False and key == "codex" and os.path.exists(CODEX_DUE):
        codex_due(time.time())      # the next start asks the group again
    return works


def _ask_tool(key):
    """Serialize probes of the same saved credentials. Never mark a newer file with an older answer."""
    path = sign_in_path(key)
    version = file_version(path)
    if not version:
        return None
    try:
        os.makedirs(os.path.dirname(SIGNED_OUT), exist_ok=True)
        with sb.file_lock(SIGNED_OUT + ".lock", wait=0):
            if key == "claude" and path == CLAUDE_TOKEN:
                token = account_read(key)
                # a copy that doesn't use the token doesn't get to judge it either
                gone = claude_token_dead(token, CLAUDE_SHIM if claude_other_copy() else "claude") if token else True
            else:
                gone = {"claude": claude_login_dead, "codex": codex_dead, "gh": gh_dead}[key]()
            if path != sign_in_path(key) or file_version(path) != version:
                return None
            seen = sb.read_json(SIGNED_OUT, {}) or {}
            verified = seen.setdefault("verified", {})
            verified.pop(path, None)
            if gone is True:
                seen[path] = version
            elif gone is False:
                seen.pop(path, None)
                verified[path] = {"version": version, "at": time.time()}
            sb.write_json(SIGNED_OUT, seen, mode=0o600)
            return None if gone is None else not gone
    except OSError:
        return None


def portal_logged_in(key, fresh=False):
    """Signed in, by the saved files. fresh=True asks the tool itself first (up to ASK_LIMIT seconds)."""
    if fresh and key in ("claude", "codex", "gh"):
        ask_tool(key)
    if key in ("claude", "codex"):
        path = sign_in_path(key)
        if nonempty(path):
            return saved_sign_in(path)  # unrelated environment keys cannot hide rejection
    if key == "gh":
        return gh_ok()
    if key == "t3connect":
        return t3_connect_on()
    if key == "antigravity":
        return antigravity_ok(fresh)
    for name, _, _, files, envs, _ in AGENTS:
        if name == key:
            return logged_in(files, envs)
    return False


# ---------- which account each AI login is (the Account tab's per-machine table) ----------

# The owner may sign in to different Claude / ChatGPT / Google accounts on each machine, so the page names the
# account on each one. Read from the agents' own files; never a token, only the email they record.
ACCOUNT_KEYS = ("claude", "codex", "antigravity")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}")
# Claude's one-year token is copied between this person's machines (the newest wins). This marker keeps this
# machine's Claude account its own: federation neither copies a token here nor takes this one elsewhere.
CLAUDE_OWN = os.path.join(HOME, ".config", "treehouse", "claude-own-account")


def _jwt_claims(tok):
    import base64
    try:
        part = tok.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return claims if isinstance(claims, dict) else {}
    except (AttributeError, IndexError, ValueError, TypeError):
        return {}


def login_account(key):
    """The email (or GitHub login) a finished login belongs to, "" when the files don't say."""
    try:
        if key == "claude":
            if not nonempty(os.path.join(HOME, ".claude", ".credentials.json")):
                return ""  # the one-year token (`claude setup-token`) doesn't carry an email
            with open(os.path.join(HOME, ".claude.json")) as f:
                v = ((json.load(f) or {}).get("oauthAccount") or {}).get("emailAddress")
        elif key == "codex":
            with open(os.path.join(HOME, ".codex", "auth.json")) as f:
                d = json.load(f) or {}
            if not (d.get("tokens") or {}).get("id_token"):
                return "an API key" if d.get("OPENAI_API_KEY") else ""
            v = _jwt_claims(d["tokens"]["id_token"]).get("email")
        elif key == "antigravity":
            with open(AGY_TOKEN) as f:
                v = (json.load(f) or {}).get("id_token_email")
        elif key == "gh":
            with open(os.path.join(HOME, ".config", "gh", "hosts.yml")) as f:
                m = re.search(r"^\s+user:\s*([A-Za-z0-9-]{1,39})\s*$", f.read(), re.M)
            return m.group(1) if m else ""
        else:
            return ""
    except (OSError, ValueError, AttributeError, TypeError):
        return ""
    return v if isinstance(v, str) and EMAIL_RE.fullmatch(v) else ""


def portal_logout(key):
    """Sign this machine out of one AI account (the per-machine table's "Sign out"), so a different account can sign
    in here. Leave the group before removing the file so a concurrent push cannot sign this machine back in."""
    def out():
        _set_account_group(key, f"{me_box()}-{time.time_ns() % 1000000000}")
        return _logout_files(key)
    with _account_work((key,), wait=WORK_WAIT) as got:
        error, done = _leave_group(key, out, signing_out=True) if got else (BUSY.format(ACCOUNT_LABELS[key]), None)
        return {"ok": False, "error": error} if error else done


def _leave_group(key, leave, signing_out=False):
    """Run leave() while nothing can change the sign-in, and only when what is on disk at that moment is what another machine of
    the group has too. (why not, None) or ("", its result). _account_work holds."""
    if key != "codex":
        if key == "antigravity":    # it doesn't change when used, but another machine may not have it yet
            _account_push(_linked(), None, (key,), 10)
        with sb.file_lock(ACCOUNTS_CONF + ".lock"):
            return "", leave()
    for _ in range(3):      # Codex may save a renewal while the others are asked: then they get that one
        text = fed_read(CODEX_AUTH)
        error = _codex_hand_over(text, signing_out)
        if error:
            return error, None
        try:
            with sb.file_lock(ACCOUNTS_CONF + ".lock"), _codex_file():     # its own lock: it can't save in between
                if fed_read(CODEX_AUTH) == text:
                    return "", leave()
        except TimeoutError:
            pass
    return BUSY.format(ACCOUNT_LABELS[key]), None


def _logout_files(key):
    files = {"claude": [os.path.join(HOME, ".claude", ".credentials.json"), CLAUDE_TOKEN],
             "codex": [os.path.join(HOME, ".codex", "auth.json")], "antigravity": [AGY_TOKEN]}[key]
    for f in files:
        try:
            os.unlink(f)
        except FileNotFoundError:
            pass
    if key == "codex":
        _codex_note(had=None, ended=None)
    _not_stale(key)
    if key == "antigravity":
        try:
            os.unlink(AGY_CHECK)
        except FileNotFoundError:
            pass
    label = {"claude": "Claude", "codex": "ChatGPT", "antigravity": "Google (Antigravity)"}[key]
    return {"ok": True, "message": f"Signed out of {label} on {me_box()}. You can sign in again with any account."}


# AI subscriptions per machine (Claude, ChatGPT, Google): machines in the same group for a provider share one sign-in,
# copied between them (the newest wins). Each person's linked machines start in their shared group ("").
# An explicit choice always wins, including private groups created before the machine was updated.
# What is copied: Claude's one-year token (`claude setup-token`), Codex's ~/.codex/auth.json, Antigravity's token
# file. Codex's refresh token rotates when used: see "one ChatGPT sign-in, many machines" below.
# CLAUDE_OWN stays as the marker older treehouse versions read for "not in the shared Claude group".
ACCOUNTS_CONF = os.path.join(HOME, ".config", "treehouse", "accounts.json")
GROUP_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
CODEX_AUTH = os.path.join(HOME, ".codex", "auth.json")
ACCOUNT_FILES = {"claude": os.path.join(HOME, ".config", "treehouse", "claude-token"), "codex": CODEX_AUTH, "antigravity": AGY_TOKEN}
ACCOUNT_MAX = 64 << 10


def _accounts_conf():
    c = sb.read_json(ACCOUNTS_CONF, None)
    if isinstance(c, dict) and isinstance(c.get("groups", {}), dict):
        return c
    # An unreadable choice must never silently opt a private machine back into sharing.
    return {"groups": dict.fromkeys(ACCOUNT_FILES, me_box())} if os.path.lexists(ACCOUNTS_CONF) else {}


def account_group(key, conf=None):
    groups = (_accounts_conf() if conf is None else conf).get("groups", {})
    if key in groups:
        g = groups[key]
        return g if isinstance(g, str) and (not g or GROUP_RE.fullmatch(g)) else me_box()
    if key == "claude":
        return me_box() if os.path.exists(CLAUDE_OWN) else ""
    # ChatGPT and Google started private before, in a group named after the machine. One that others joined goes on.
    peers = (sb.read_json(FED_STATE, {}) or {}).get("peers") or {}
    joined = any(isinstance(v, dict) and (v.get("account_groups") or {}).get(key) == me_box() for v in peers.values())
    return me_box() if joined else ""


def _linked():
    """Every machine linked with this one, also one that is off."""
    return sorted((set(sb.boxes(CFG)) | set(fed_peers())) - {me_box()})


# Until version 3.1 a machine's own ChatGPT and Google group was named after it, and another one could join that. The machine
# itself never knew: only the one that joined did. So a machine that says it shares with everyone may in truth be in a group named
# after it, and only the answer of each other machine tells. One answer is enough for good: joining now takes the group a machine
# says it is in. What was heard is kept, so that a machine that is off only matters if it never answered at all.

def _heard(key, infos=None):
    """{machine: the group it said it is in}, from now (infos) or before."""
    kept = (_accounts_conf().get("heard") or {}).get(key)
    now = {m: str((v.get(key) or {}).get("group") or "") for m, v in (infos or {}).items() if v is not None}
    return {**(kept if isinstance(kept, dict) else {}), **now}


def account_waits(key):
    """The machines whose answer can still change which group this one is in. Empty: it is certain."""
    conf = _accounts_conf()
    if key == "claude" or key in conf.get("groups", {}) or account_group(key, conf):
        return []
    return sorted(set(_linked()) - set(_heard(key)))


def _group_sure(key):
    return not account_waits(key)


def _settle_groups(infos):
    """infos: what linked machines said just now. Keep it, and write down that this machine's own group goes on when one is in it."""
    for key in ("codex", "antigravity"):
        with sb.file_lock(ACCOUNTS_CONF + ".lock"):
            heard, conf = _heard(key, infos), _accounts_conf()
            named = sorted({m for m, g in heard.items() if m == g} | set((conf.get("named") or {}).get(key) or []))
            if heard and heard != (conf.get("heard") or {}).get(key):
                conf.setdefault("heard", {})[key] = heard
                conf.setdefault("named", {})[key] = named
                os.makedirs(os.path.dirname(ACCOUNTS_CONF), mode=0o700, exist_ok=True)
                sb.write_json(ACCOUNTS_CONF, conf, mode=0o600)
            if me_box() in heard.values():
                keep_named_group(key, me_box())


def _peer_waits(key, peer, infos):
    """The machines whose answer can still change which group `peer` is in."""
    v = infos[peer][key]
    if key == "claude" or v.get("group") or v.get("sure") is True:
        return []
    known = {m for m, w in infos.items() if w is not None}
    # when it once had a group named after it, what the others said before may be from before somebody joined that
    if peer not in ((_accounts_conf().get("named") or {}).get(key) or []):
        known |= set(_heard(key))
    return sorted(set(_linked()) - known - {peer})


def _peer_sure(key, peer, infos):
    """Is the group that `peer` says it is in certain?"""
    if infos[peer][key].get("group") or key == "claude" or infos[peer][key].get("sure") is True:
        return True     # what it chose or found out itself counts, also when an old partner still names its group after it
    return not _peer_waits(key, peer, infos) and peer not in _heard(key, infos).values() and account_group(key) != peer


WORK_WAIT = 15
BUSY = "The {} sign-in on this machine is being copied or renewed right now. Try again in a minute."


@contextlib.contextmanager
def _account_work(keys, wait):
    """Whatever moves a sign-in or its group holds this from its first look to its last delivery: yields the keys it got.
    Never needed to answer another machine's question or to take its copy, so two machines can't wait for each other."""
    with contextlib.ExitStack() as stack:
        got = []
        os.makedirs(os.path.join(HOME, ".sharedbox"), exist_ok=True)
        for k in sorted(keys):
            try:
                stack.enter_context(sb.file_lock(os.path.join(HOME, ".sharedbox", f"sign-in-{k}.lock"), wait=wait))
                got.append(k)
            except TimeoutError:
                pass
        yield got


def keep_named_group(key, g):
    """Another machine is in the group named after this one, and nothing was chosen here: write it down. ACCOUNTS_CONF is locked."""
    conf = _accounts_conf()
    if key == "claude" or g != me_box() or key in conf.get("groups", {}):
        return False
    conf.setdefault("groups", {})[key] = g
    os.makedirs(os.path.dirname(ACCOUNTS_CONF), mode=0o700, exist_ok=True)
    sb.write_json(ACCOUNTS_CONF, conf, mode=0o600)
    return True


def claude_group():
    return account_group("claude")


def _file_hash(path):
    import hashlib
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def _codex_refresh(text):
    try:
        dt = datetime.datetime.fromisoformat(json.loads(text).get("last_refresh"))
        return int((dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)).timestamp())
    except (TypeError, ValueError, AttributeError, OSError, OverflowError):
        return None


def _who(key, text):
    """Which account a sign-in is of, as a digest: for comparing, never the provider's own IDs. "" when it doesn't say."""
    import hashlib
    try:
        d = json.loads(text)
        if key == "codex":
            c = _jwt_claims(d["tokens"].get("id_token"))
            who = [d["tokens"].get("account_id"), c.get("sub"), c.get("email")]
            who = who if who[0] and who[1] else None
        else:
            who = d.get("id_token_email") or d["token"].get("refresh_token")
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""
    return hashlib.sha256(json.dumps([key, who]).encode()).hexdigest()[:24] if who else ""


def _copy(key, text):
    """Which copy of a sign-in this is, as a digest of its refresh token: the same one, or not."""
    import hashlib
    try:
        d = json.loads(text)
        token = d["tokens"]["refresh_token"] if key == "codex" else d["token"].get("refresh_token")
    except (ValueError, KeyError, TypeError, AttributeError):
        return ""
    return hashlib.sha256(f"{key}:{token}".encode()).hexdigest()[:32] if token and isinstance(token, str) else ""


def _logins(text):
    """What a sign-in says about the moment somebody signed in, which renewals keep, as digests. [] when it says nothing."""
    import hashlib
    try:
        t = json.loads(text)["tokens"]
        c, d = _jwt_claims(t.get("id_token")), _jwt_claims(t.get("access_token"))
        said = {"owner": t.get("login_owner_id"), "time": c.get("auth_time"), "session": d.get("session_id") or c.get("sid")}
    except (ValueError, KeyError, TypeError, AttributeError):
        return []
    return [hashlib.sha256(f"{k}:{v}".encode()).hexdigest()[:32] for k, v in said.items() if v and isinstance(v, (str, int))]


def _shared_before(key, text, v, notes):
    """Does a machine that says v hold a copy of this very sign-in, or one this machine had before it? Then the two share it
    already, and no third machine's answer changes that."""
    if key == "antigravity":
        return bool(v.get("copy")) and v["copy"] in (_copy(key, text), *(notes.get("google") or []))
    now = {"saved": _codex_refresh(text), "copy": _copy(key, text)}
    was = [now, *(notes.get("was") or [])]
    if "issued" not in v:
        return v.get("age") in [w["saved"] for w in was if w["saved"]]
    return bool(v.get("who")) and v["who"] == _who(key, text) and (
        bool(v.get("copy")) and v["copy"] in [w["copy"] for w in was] or bool(set(v.get("logins") or []) & set(_logins(text))))


def _is_stale(key, conf=None):
    """Did this sign-in come along from another group? It stays so when it is renewed: only the new group's own, or a new
    sign-in here, ends that."""
    conf = _accounts_conf() if conf is None else conf
    mark, who = ((conf.get(n) or {}).get(key) for n in ("stale", "stale_who"))
    return bool(mark and mark == _file_hash(ACCOUNT_FILES[key]) or who and who == _who(key, fed_read(ACCOUNT_FILES[key])))


def _not_stale(key):
    """ACCOUNTS_CONF is locked."""
    conf = _accounts_conf()
    if [(conf.get(n) or {}).pop(key, None) for n in ("stale", "stale_who")] != [None, None]:
        sb.write_json(ACCOUNTS_CONF, conf, mode=0o600)


def account_age(key):
    """How new this machine's sign-in is (seconds since the epoch), 0 without one. Right after a machine moves group
    its sign-in counts as the oldest (the group's own wins) until it changes. Codex: its last_refresh."""
    path = ACCOUNT_FILES[key]
    try:
        mt = int(os.path.getmtime(path))
    except OSError:
        return 0
    if _is_stale(key):
        return 1
    if key == "codex":
        try:
            with open(path) as f:
                return _codex_refresh(f.read(ACCOUNT_MAX + 1)) or mt
        except OSError:
            return mt
    return mt


def set_account_group(key, g):
    """Move this machine to group g ("" = shared) for one provider. Returns why it can't yet, or ""."""
    with _account_work((key,), wait=WORK_WAIT) as got:
        if not got:
            return BUSY.format(ACCOUNT_LABELS[key])
        if g == account_group(key):
            with sb.file_lock(ACCOUNTS_CONF + ".lock"):
                _set_account_group(key, g)      # chosen now, also when it was that before
            return ""
        error, _ = _leave_group(key, lambda: _set_account_group(key, g))
        if not error:
            _alone_in_group(key)
        return error


def _alone_in_group(key):
    """What a machine brought along is its group's own when it is certain that no other machine there has a sign-in."""
    if key == "claude" or not _is_stale(key):
        return
    g, kept = account_group(key), _heard(key)

    def free(m, v):
        if v is None:
            return kept.get(m, g) != g and m != g   # off, but it was in another group
        v = v.get(key) or {}
        # when each brought its own along, the first name's counts
        return str(v.get("group") or "") != g or not v.get("age") or v["age"] == 1 and me_box() < m
    infos = ask_linked(_linked(), 10)
    if infos and all(free(m, v) for m, v in infos.items()):
        with sb.file_lock(ACCOUNTS_CONF + ".lock"):
            if account_group(key) == g:
                _not_stale(key)


def _set_account_group(key, g):
    conf = _accounts_conf()
    old = account_group(key, conf)
    conf.setdefault("groups", {})[key] = g
    if g != old:
        conf.setdefault("stale", {})[key] = _file_hash(ACCOUNT_FILES[key])
        conf.setdefault("stale_who", {})[key] = _who(key, fed_read(ACCOUNT_FILES[key])) if key != "claude" else ""
    os.makedirs(os.path.dirname(ACCOUNTS_CONF), mode=0o700, exist_ok=True)
    sb.write_json(ACCOUNTS_CONF, conf, mode=0o600)
    if key == "codex":
        _codex_note(ended=None)     # chosen now: what was ended before no longer counts
    if key == "claude":  # older machines read only this marker
        if g:
            with open(CLAUDE_OWN, "w") as f:
                f.write(str(int(time.time())) + "\n")
        else:
            try:
                os.unlink(CLAUDE_OWN)
            except FileNotFoundError:
                pass
    fed_nudge()


def set_claude_group(g):
    return set_account_group("claude", g)


def claude_own(on):
    """Signed in or out for this machine only: it leaves the shared group (a named group it's in is kept when
    signing in, so a new sign-in there reaches the machines sharing it)."""
    return set_claude_group(me_box()) if on and (not claude_group() or not os.path.exists(CLAUDE_TOKEN)) else ""


def claude_token_info():
    """For machines on an older treehouse (they ask only about Claude)."""
    g = claude_group()
    return {"ok": True, "mtime": account_age("claude"), "own": bool(g), "group": g}


def accounts_info():
    """Every provider's group and how new its sign-in is here (never the sign-in itself)."""
    accounts = {k: {"group": account_group(k), "age": account_age(k)} for k in ACCOUNT_FILES}
    for key in ("claude", "codex"):
        accounts[key]["state"] = sign_in_state(key)
    for key, a in accounts.items():
        a["waits"] = account_waits(key)
        a["sure"] = not a["waits"]
    text, notes = account_read("codex"), codex_observe()
    accounts["antigravity"]["copy"] = _copy("antigravity", account_read("antigravity"))
    # issued: when ChatGPT made it, by its clock. "age" goes by a machine's clock and is there for an older treehouse
    accounts["codex"].update(issued=_codex_times(text)[0], who=_who("codex", text), stale=_is_stale("codex"),
                             copy=_copy("codex", text), logins=_logins(text),
                             ended=(notes.get("ended") or {}).get("issued"), signed_out=bool(notes.get("ended")))
    return {"ok": True, "accounts": accounts}


def account_read(key):
    try:
        with open(ACCOUNT_FILES[key]) as f:
            text = f.read(ACCOUNT_MAX + 1)
    except OSError:
        return ""
    if not account_valid(key, text):
        return ""
    return text.strip() if key == "claude" else text


def account_valid(key, text):
    if not isinstance(text, str) or not text or len(text) > ACCOUNT_MAX:
        return False
    if key == "claude":
        return bool(CLAUDE_TOKEN_RE.fullmatch(text.strip()))
    try:
        d = json.loads(text)
    except ValueError:
        return False
    if key == "codex":
        return (isinstance(d, dict) and not d.get("OPENAI_API_KEY") and d.get("auth_mode") in (None, "chatgpt")
                and isinstance(d.get("tokens"), dict) and bool(d["tokens"].get("refresh_token")))
    return isinstance(d, dict) and isinstance(d.get("token"), dict)


def account_write(key, text, age, expected=None):
    """Take a sign-in from another machine in the same group (0600, atomically), dated as it was there."""
    if key == "claude":
        return save_claude_token(text.strip(), mtime=age)
    path = ACCOUNT_FILES[key]
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.realpath(path)))
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.utime(tmp, (age, age))
        with _codex_file() if key == "codex" else contextlib.nullcontext():
            if expected is not None and file_version(path) != expected:
                return False  # the provider refreshed its own file while we were preparing the copy
            os.replace(tmp, os.path.realpath(path))
    except TimeoutError:
        return False
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    if key == "antigravity":
        try:
            os.unlink(AGY_CHECK)
        except FileNotFoundError:
            pass
    return True


def _same_subscription(key, old, new):
    a, b = json.loads(old), json.loads(new)
    if key == "codex":
        a, b = a["tokens"], b["tokens"]
        # Members of one workspace can share its account ID. Keep separate user identities apart.
        first, second = (_jwt_claims(tokens.get("id_token")) for tokens in (a, b))
        return (bool(a.get("account_id")) and a["account_id"] == b.get("account_id")
                and isinstance(first.get("sub"), str) and bool(first["sub"])
                and first.get("sub") == second.get("sub") and first.get("email") == second.get("email"))
    return (bool(a.get("id_token_email")) and a["id_token_email"] == b.get("id_token_email")
            or bool(a["token"].get("refresh_token")) and a["token"]["refresh_token"] == b["token"].get("refresh_token"))


def account_put(req):
    """`box _portal account-put`: another machine's newer sign-in for a group this machine is in."""
    key = req.get("key") if isinstance(req, dict) else None
    if not isinstance(key, str) or key not in ACCOUNT_FILES or type(req.get("age")) is not int:
        return {"ok": False, "error": "bad request"}
    with sb.file_lock(ACCOUNTS_CONF + ".lock"):
        return _account_put(key, req)


def _account_put(key, req):
    version = file_version(ACCOUNT_FILES[key])
    age, text = req["age"], req.get("text")
    current = account_age(key)
    keep_named_group(key, req.get("group"))
    kept = {"ok": True, "kept": True}
    if req.get("group") != account_group(key):
        return kept
    # An older treehouse doesn't say how sure it is. While this machine isn't, it takes only a later one of the account it has.
    if not _group_sure(key) and req.get("sure") is not True and not (
            account_valid(key, req.get("text")) and account_read(key) and _same_subscription(key, account_read(key), req["text"])):
        return kept
    if key != "codex" and (age <= max(1, current) or age > time.time() + 600):
        return kept
    if not account_valid(key, text):
        return {"ok": False, "error": "bad sign-in"}
    stale = _is_stale(key)
    if version and key != "claude" and not stale:
        # Another subscription or an API key is in use here, chosen or from before an upgrade. Only signing out or moving
        # to the group makes way for the group's own. Compare locally.
        old = account_read(key)
        if not old or not _same_subscription(key, old, text):
            return dict(kept, different_account=True)
    if key == "codex":
        old, issued = account_read(key), _codex_times(text)[0]
        ended = codex_observe().get("ended")
        if version and old and _same_subscription(key, old, text):
            theirs = {"who": _who(key, text), "issued": issued, "copy": _copy(key, text), "logins": _logins(text)}
            if stale and _shared_before(key, old, theirs, codex_observe()):     # the group is on this very sign-in: the later one counts
                _not_stale(key)
                stale = False
            if not stale and not _codex_later(issued, _codex_times(old)[0]):
                return kept
        elif not version and ended and not _codex_later(issued, ended.get("issued")):
            return kept         # signed out here since: only a later sign-in counts
    if not account_write(key, text, age, expected=version):
        return kept
    _not_stale(key)
    if req.get("from") in _linked() and _heard(key).get(req["from"]) != req["group"]:
        conf = _accounts_conf()     # the lock is held: its group as it says it now
        conf.setdefault("heard", {}).setdefault(key, {})[req["from"]] = req["group"]
        sb.write_json(ACCOUNTS_CONF, conf, mode=0o600)
    if key == "codex":
        codex_observe()
        _codex_given(text, str(req.get("from") or ""))
        codex_due()
    return {"ok": True}


def peer_accounts(peer, timeout=60):
    """{key: {"group", "age"}} on another machine; an older treehouse answers only for Claude."""
    info = fed_send_json(peer, "box _portal accounts-info", timeout=timeout)
    if info.get("ok") and isinstance(info.get("accounts"), dict):
        return {k: v for k, v in info["accounts"].items() if k in ACCOUNT_FILES and isinstance(v, dict)}
    if info.get("error") == "no answer":
        return None
    old = fed_send_json(peer, "box _portal claude-token-info", timeout=timeout)
    if not old.get("ok"):
        return None
    g = old["group"] if isinstance(old.get("group"), str) else (peer if old.get("own") else "")
    return {"claude": {"group": g, "age": int(old.get("mtime") or 0), "old": True}}


def _at_once(ask, peers):
    """{machine: ask(machine)}, all at the same time: one that sleeps must not hold up the others."""
    peers = list(peers)
    if not peers:
        return {}
    with ThreadPoolExecutor(min(16, len(peers))) as pool:
        return dict(zip(peers, pool.map(ask, peers)))


def ask_linked(peers, timeout=60):
    """{machine: peer_accounts, or None without an answer}"""
    return _at_once(lambda p: peer_accounts(p, timeout=timeout), peers)


def account_push(peers, notes=None, keys=None, wait=WORK_WAIT):
    """Copy this machine's sign-ins to the peers in the same group that have an older one (or none)."""
    with _account_work(keys or ACCOUNT_FILES, wait) as got:
        return _account_push(peers, notes, got)


def _account_push(peers, notes, keys, timeout=60):
    """account_push while _account_work holds. {(machine, key): its answer} for what was sent."""
    mine = {}
    for k in keys:
        version = file_version(ACCOUNT_FILES[k])
        text = account_read(k)
        age = account_age(k)
        if text and age > 1 and saved_sign_in(ACCOUNT_FILES[k]):
            mine[k] = (text, age, version)
    if not mine:
        return {}
    there = ask_linked(peers, timeout)
    _settle_groups(there)
    if not all(_group_sure(k) and all(_peer_sure(k, p, there) for p, v in there.items() if v and k in v) for k in mine):
        there.update(ask_linked([m for m in _linked() if m not in there], timeout))
        _settle_groups(there)
    for k in mine:      # known only from what another machine said before: written down, it stays so
        if account_group(k) == me_box():
            with sb.file_lock(ACCOUNTS_CONF + ".lock"):
                keep_named_group(k, me_box())
    sent, notes_here = {}, codex_observe()
    if "codex" in mine and any(v and "codex" in v and _shared_before("codex", mine["codex"][0], v["codex"], notes_here) for v in there.values()):
        _codex_is_shared()

    def send(peer):
        said = []
        for k, (text, age, version) in mine.items():
            v, g = (there[peer] or {}).get(k), account_group(k)
            if not v or str(v.get("group")) != g:
                continue
            if not _shared_before(k, text, v, notes_here) and not (_group_sure(k) and _peer_sure(k, peer, there)):
                continue    # account_groups says who is being waited for
            if k == "codex":
                go = _codex_goes(text, v, notes_here)
            else:
                go = int(v.get("age") or 0) < age
            r = {"different_account": True} if go is None else {}
            if go:
                if file_version(ACCOUNT_FILES[k]) != version:
                    continue  # the sign-in changed during SSH discovery, retry on the next pass
                if v.get("old"):  # an older treehouse: its own Claude-only call
                    r = fed_send_json(peer, "box _portal claude-token-put",
                                      json.dumps({"token": text.strip(), "mtime": age, "group": g}), timeout=timeout)
                else:
                    r = fed_send_json(peer, "box _portal account-put",
                                      json.dumps({"key": k, "text": text, "age": age, "group": g, "sure": True,
                                                  "from": me_box()}), timeout=timeout)
                sent[peer, k] = r
                if k == "codex" and r.get("error"):     # no answer: it may have arrived all the same
                    _codex_is_shared()
            if r.get("different_account"):
                said.append(f"{peer} kept a different {ACCOUNT_LABELS[k]} sign-in. Sign out there and choose Shared account to replace it.")
            elif r.get("ok") and not r.get("kept"):
                said.append(f"{ACCOUNT_LABELS[k]} sign-in copied to {peer}")
                if k == "codex":
                    _codex_given(text, peer)
        return said
    for said in _at_once(send, peers).values():
        if notes is not None:
            notes.extend(said)
    return sent


def claude_push(peers, notes=None):
    account_push(peers, notes, keys=("claude",))


ACCOUNT_LABELS = {"claude": "Claude", "codex": "ChatGPT", "antigravity": "Google (Antigravity)"}


def account_groups(key):
    """{machine: {"group", "signed_in", "age"}} for one provider, this machine and every connected one, asked now."""
    here = me_box()
    age = account_age(key)
    out = {here: {"group": account_group(key), "signed_in": portal_logged_in(key), "age": age}}
    if key == "codex":
        out[here].update(issued=_codex_times(account_read(key))[0], who=_who(key, account_read(key)))
    if key in ("claude", "codex"):
        out[here]["state"] = sign_in_state(key)
    infos = ask_linked(sorted(fed_peers()))
    _settle_groups(infos)
    out[here].update(group=account_group(key), waits=account_waits(key), sure=_group_sure(key))
    for peer in sorted(infos):
        v = (infos[peer] or {}).get(key)
        if v is not None:
            out[peer] = {"group": str(v.get("group") or ""), "signed_in": bool(v.get("age")),
                         "age": int(v.get("age") or 0), "old": bool(v.get("old")), "issued": v.get("issued"),
                         "who": v.get("who"), "sure": v.get("sure") is True}
            if key in ("claude", "codex"):
                state = v.get("state")
                if state not in ("verified", "saved", "missing", "rejected"):
                    state = "saved" if v.get("age") else "missing"
                out[peer].update(state=state, signed_in=state in ("saved", "verified"))
            out[peer]["waits"] = _peer_waits(key, peer, infos)
    return out


def account_share(key, choice, box=None):
    """Put `box` (default: this machine) on a subscription for one provider: choice "all" (the shared one), "none"
    (its own), or another machine's name (the same one as that machine). Then copy that group's sign-in there now."""
    label = ACCOUNT_LABELS[key]
    here = me_box()
    box = box or here
    groups = account_groups(key)
    if box not in groups:
        return {"ok": False, "error": f"{box} isn't connected to this machine yet. Machines connect by themselves "
                                      "within a few minutes; try again later."}
    if groups[box].get("old") and key != "claude":
        return {"ok": False, "error": f"{box} needs a treehouse update first."}
    if choice == "all":
        g = ""
    elif choice == "none":  # a group of its own: named after it, unless another machine uses that name, or is off and may
        taken = {v["group"] for m, v in groups.items() if m != box}
        g = box if box not in taken and not set(_linked()) - set(groups) else f"{box}-{time.time_ns() // 1000 % 100000000}"
    elif choice in groups and choice != box:
        g = groups[choice]["group"]
        if not g and not groups[choice].get("sure") and any(v["group"] == choice for m, v in groups.items() if m != choice):
            g = choice      # shared since before an upgrade, and only the machine that joined knows it
        elif not g and groups[choice].get("waits") and choice != here:
            return {"ok": False, "error": f"{choice} can't be sure yet which machines share its {label} sign-in: "
                                          f"{', '.join(groups[choice]['waits'])} has been off since the update. Turn it on once, or say all "
                                          f"instead of {choice}."}
    else:
        return {"ok": False, "error": f"say all, none or the name of another machine ({', '.join(sorted(groups))})"}
    if box == here:
        error = set_account_group(key, g)
        if error:
            return {"ok": False, "error": error}
    elif groups[box].get("old"):
        r = fed_send_json(box, f"box _portal claude-group-set {shlex.quote(g or '-')}", timeout=60)
    else:
        r = fed_send_json(box, f"box _portal account-group-set {key} {shlex.quote(g or '-')}", timeout=90)
    if box != here and not r.get("ok"):
        return {"ok": False, "error": str(r.get("error") or f"{box} didn't answer.")[:300]}
    groups, notes, came = account_groups(key), [], ""   # as it is now: what came along may count as the group's own
    if box not in groups or groups[box]["group"] != g and not groups[box].get("old"):
        return {"ok": False, "error": f"{box} didn't confirm the change. Look at it with: box login {key} --machines"}
    # the newest sign-in in that group copies itself to the rest now (here, or by asking the machine that has it). Machines
    # there can have different accounts, so each one's newest gets its turn
    holders = sorted(((v.get("issued") or 0, v["age"], m) for m, v in groups.items()
                      if v["group"] == g and v["age"] > 1 and v.get("state") != "rejected"), reverse=True)
    for src in list({groups[m].get("who") or "": m for *_, m in reversed(holders)}.values()):
        if src == here:
            account_push([m for m in groups if m != here], notes, keys=(key,))
        else:
            r = fed_send_json(src, f"box _portal account-push {key}", timeout=300)
            notes += [n for n in r.get("notes") or [] if isinstance(n, str)]
        came = src if f"{label} sign-in copied to {box}" in notes else came
    after = account_groups(key)
    groups = {**groups, **after}
    st = sb.read_json(FED_STATE, {}) or {}  # the dashboard shows the new groups now, not after the next link pass
    known = [m for m in groups if m != here and isinstance((st.get("peers") or {}).get(m), dict)]
    for m in known:
        st["peers"][m].setdefault("account_groups", {})[key] = groups[m]["group"]
        if key == "claude":
            st["peers"][m].update(claude_group=groups[m]["group"], claude_own=bool(groups[m]["group"]))
    if known:
        sb.write_json(FED_STATE, st, mode=0o600)
    mates = sorted(m for m, v in groups.items() if v["group"] == g and m != box)
    msg = f"{box} now uses " + (f"the same {label} subscription as {', '.join(mates)}." if mates else
                                f"its own {label} subscription." if g else f"the shared {label} subscription.")
    if key in ("claude", "codex"):
        msg = f"{box} is in the {label} sign-in group" + (f" with {', '.join(mates)}." if mates else ".")
        msg += f" Check that the sign-in works: box login {key} --check" + (f" --on {box}" if box != here else "")
    signed_in = [m for m in mates if groups[m]["signed_in"]]
    kept = f"{box} kept a different {label} sign-in"
    if any(n.startswith(kept) for n in notes) or groups[box].get("who") and any(
            groups[m].get("who") not in (None, "", groups[box]["who"]) for m in signed_in):
        msg += f" {kept}. Sign out there and choose Shared account to replace it."
    elif signed_in and not groups[box]["signed_in"]:
        off = sorted({w for m in (box, *signed_in) for w in groups[m].get("waits") or []})
        msg += " It doesn't have the others' sign-in yet: " + (
            f"{', '.join(off)} must be on once first." if off else "it is copied within about 10 minutes.")
    elif key == "antigravity" and came:
        msg += f" Its sign-in was copied from {came}."
    elif key == "antigravity" and not signed_in and not groups[box]["signed_in"]:
        msg += f" Nobody there is signed in yet: sign in to {label} on {box}."
    elif key == "antigravity" and not signed_in:
        msg += f" It keeps the sign-in it has; sign out of {label} on {box} and in again to use another account."
    msg += "".join(f" {n}" for n in dict.fromkeys(notes) if "kept a different" in n and not n.startswith(kept))
    return {"ok": True, "message": msg, "groups": {m: v["group"] for m, v in groups.items()}}


def account_tick():
    """From the janitor's tick, about every 10 minutes: copy ChatGPT / Google sign-ins to the machines sharing them, for
    whoever missed it when it changed, and renew the ChatGPT one in time. Claude goes with the link pass."""
    codex_observe()
    if len(sb.boxes(CFG)) < 2:
        return codex_due(off=True)
    if not all(map(_group_sure, ACCOUNT_FILES)):
        _settle_groups(ask_linked(_linked(), 20))
    for key in ("codex", "antigravity"):
        with _account_work((key,), wait=0) as got:
            if got:
                _alone_in_group(key)
    peers = (sb.read_json(FED_STATE, {}) or {}).get("peers") or {}
    keys = [k for k in ("codex", "antigravity") if account_read(k) and any(  # someone shares it (as last seen)
        isinstance(v, dict) and (v.get("account_groups") or {}).get(k, account_group(k)) == account_group(k) for v in peers.values())]
    if keys:
        account_push(sorted(fed_peers()), keys=keys)
    if "codex" in keys:
        codex_watch()
        codex_tick()
    else:
        codex_due(off=True)


# ---------- one ChatGPT sign-in, many machines ----------
#
# How Codex 0.180.0 renews (codex-rs/login/src/auth/manager.rs): in the last 5 minutes of the access token's life, or when
# ChatGPT answers 401. Right before, it reads auth.json again and takes a newer one of the same account instead. The refresh
# token works once: a second machine that sends it gets "already used", keeps the old sign-in, and takes a newer file at its
# next request, without a restart. All copies end at the same moment, so every busy machine would renew in the same minutes.
# Hence: 1. one machine renews long before, when all the others agree (codex_pass), 2. a changed file goes out at once
# (codex_watch), 3. an old copy or a rejected sign-in asks the group for a newer one (codex_start, codex_fetch). Whenever
# something isn't certain, nothing happens and Codex renews by itself, as it would without treehouse. `codex login` and
# `codex logout` end the old sign-in at ChatGPT, for every machine.

RENEW_AHEAD = 86400     # at most this long before the end; a quarter of its life when that is shorter
RENEW_LIMIT = 600       # how long to listen for the end of a renewal; Codex itself gives up after 45 s
RENEW_AGAIN = 3600      # after one that didn't work
PROMISE = 1800          # how long a machine that agreed doesn't renew ahead itself; longer than RENEW_LIMIT and all the asking
CODEX_LIFE = 8 * 86400  # Codex's own rule for a sign-in that doesn't say when it ends
START_ROOM = 600        # with less than this left Codex may renew at any moment: only take a newer one, never renew
START_WAIT = 2          # how long a start of Codex waits for it
CODEX_NOTES = os.path.join(HOME, ".sharedbox", "codex-sign-in.json")    # never the sign-in itself. had: the last one seen here,
# shared: the groups where another machine has or had it, was: older ones of that account, google: the Google ones, ended: the one signed out here, given: which others got the last one too
CODEX_DUE = os.path.join(HOME, ".sharedbox", "codex-due")       # from when a start asks first; codex's launcher reads it


def _write(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
        os.fchmod(f.fileno(), mode)
    os.replace(tmp, path)


def _codex_times(text):
    """(issued, ends) of a saved sign-in by ChatGPT's clock, None for what it doesn't say."""
    try:
        claims = _jwt_claims(json.loads(text)["tokens"]["access_token"])
    except (ValueError, KeyError, TypeError):
        return None, None
    return tuple(int(v) if type(v) in (int, float) and 0 < v < 1 << 40 else None for v in (claims.get("iat"), claims.get("exp")))


def _codex_later(issued, than):
    """Was it certainly issued after the other one? Not knowing is no."""
    return type(issued) is int and type(than) is int and issued > than


def _codex_end(text):
    """(when it ends, how long before that the group renews it)"""
    issued, end = _codex_times(text)
    if not end:
        return (_codex_refresh(text) or int(time.time())) + CODEX_LIFE, 0
    return end, min(RENEW_AHEAD, max(0, end - issued) // 4) if issued else 0


def _codex_file():
    """Codex's own lock on auth.json: neither side replaces the file while the other is at it."""
    path = os.path.realpath(CODEX_AUTH)
    return sb.file_lock(path + ".lock", wait=5, poll=0.02) if os.path.isdir(os.path.dirname(path)) else contextlib.nullcontext()


def _codex_notes():
    d = sb.read_json(CODEX_NOTES, {})
    return d if isinstance(d, dict) else {}


def _codex_note(change=None, **changes):
    """change: from the notes to what changes in them. Returns the notes."""
    os.makedirs(os.path.dirname(CODEX_NOTES), exist_ok=True)
    with sb.file_lock(CODEX_NOTES + ".lock", wait=5):
        old = _codex_notes()
        new = {k: v for k, v in dict(old, **(change(old) if change else changes)).items() if v}
        if new != old:
            sb.write_json(CODEX_NOTES, new, mode=0o600)
        return new


def _codex_is_shared():
    g = account_group("codex")
    _codex_note(lambda old: {"shared": sorted({*(old.get("shared") or []), g})})


def _codex_given(text, machine):
    """That machine of the group has this very copy too."""
    _codex_is_shared()

    def add(old):
        was, copy = old.get("given") or {}, _copy("codex", text)
        to = was.get("to") if was.get("copy") == copy else []
        return {"given": {"copy": copy, "to": sorted({*(to or []), machine})}}
    _codex_note(add)


def codex_observe():
    """Remember which sign-in is here, or that the last one was ended (`codex logout`, or its file removed). Returns the notes."""
    def look(old):
        version, had = file_version(CODEX_AUTH), old.get("had")
        # one from before these notes may be on others of its group
        shared = old.get("shared") if had or old.get("began") else [account_group("codex")]
        if not version:
            return {"had": None, "ended": had, "shared": None} if had else {}
        if had and had.get("version") == version and not old.get("ended"):
            return {}
        text = account_read("codex")
        if not text:
            return {"had": None, "ended": None, "was": None, "shared": None}
        now = {"version": version, "who": _who("codex", text), "issued": _codex_times(text)[0], "saved": _codex_refresh(text),
               "copy": _copy("codex", text)}
        was = old.get("was") or []
        if had and had.get("who") != now["who"]:
            was, shared = [], None
        elif had and _codex_later(now["issued"], had.get("issued")) and had.get("saved"):
            was = [w for w in was if w["copy"] != had["copy"]][-9:] + [{"saved": had["saved"], "copy": had["copy"]}]
        return {"had": now, "ended": None, "shared": shared, "was": [w for w in was if w["copy"] != now["copy"]]}

    def both(old):
        google = _copy("antigravity", account_read("antigravity"))
        seen = old.get("google") or []
        return dict(look(old), began=True, google=seen if not google or google in seen else [*seen[-9:], google])
    return _codex_note(both)


def _codex_goes(text, v, notes):
    """Should this machine's sign-in go to one that says v about its own? None: it has another account's."""
    issued = _codex_times(text)[0]
    if "issued" not in v:       # an older treehouse, which takes whatever a machine's clock calls newer. Only when it surely
        return v.get("age") == 0 or v.get("age") != _codex_refresh(text) and _shared_before("codex", text, v, notes)     # has none, or one that this machine had before
    if not v.get("age"):
        return not v.get("signed_out") or _codex_later(issued, v.get("ended"))
    if not v.get("who") or v["who"] != _who("codex", text):
        return True if v.get("stale") else None
    # one brought along may be another sign-in of the same account: that machine knows, and then takes the group's
    return _codex_later(issued, v["issued"]) or bool(v.get("stale")) and v.get("copy") != _copy("codex", text)


def codex_due(at=None, off=False):
    """Write down from when a start of Codex asks the group first (the launcher only compares two numbers)."""
    text = "" if off else account_read("codex")
    try:
        if not text:
            os.unlink(CODEX_DUE)
            return
        due = str(int(at if at is not None else _codex_end(text)[0] - START_ROOM))
        if fed_read(CODEX_DUE).strip() != due:
            _write(CODEX_DUE, due + "\n")
    except OSError:
        pass


def codex_fetch(infos=None):
    """Have a machine of the group with a newer ChatGPT sign-in send it here now. True when this one's changed."""
    version, text = file_version(CODEX_AUTH), account_read("codex")
    if not text or len(sb.boxes(CFG)) < 2:
        return False    # signed out here: nobody asks for it back
    g, issued, who, stale = account_group("codex"), _codex_times(text)[0], _who("codex", text), _is_stale("codex")
    newer = []
    for m, v in (ask_linked(sorted(fed_peers()), 15) if infos is None else infos).items():
        v = (v or {}).get("codex") or {}
        if str(v.get("group")) == g and v.get("who") and v.get("state") != "rejected" and (
                _codex_later(v.get("issued"), issued) if v["who"] == who and not stale else stale):
            newer.append((v.get("issued") or 0, m))
    for _, m in sorted(newer, reverse=True)[:3]:
        fed_send_json(m, f"box _portal account-push codex {shlex.quote(me_box())}", timeout=30)
        if file_version(CODEX_AUTH) != version:
            return True
    return file_version(CODEX_AUTH) != version


def _codex_hand_over(text, signing_out):
    """Before this machine leaves its group: does another one there have this very sign-in, or a later one? If not it gets it now,
    also one that has none yet. Returns why this machine can't leave yet, or "". _account_work holds."""
    if not account_valid("codex", text) or not _linked() or not saved_sign_in(CODEX_AUTH):
        return ""
    issued, who, saved, g = _codex_times(text)[0], _who("codex", text), _codex_refresh(text), account_group("codex")
    copy, notes = _copy("codex", text), codex_observe()
    if _is_stale("codex") and g not in (notes.get("shared") or []):
        return ""       # brought along from elsewhere: this group never had it

    def look():
        """(another machine has it, those of the group that don't, those that didn't answer)"""
        infos, need = ask_linked(_linked(), 10), []
        for m, v in infos.items():
            v = (v or {}).get("codex") or {}
            if str(v.get("group")) != g:
                continue
            if not v.get("age"):
                need += [] if v.get("signed_out") else [m]
            elif "issued" not in v:
                if v["age"] == saved:
                    return True, [], []
                need.append(m)
            elif v.get("who") == who:
                if _shared_before("codex", text, v, notes):
                    _codex_is_shared()
                    if _is_stale("codex"):
                        with sb.file_lock(ACCOUNTS_CONF + ".lock"):
                            _not_stale("codex")     # back in the group it is from
                if v.get("copy") == copy or _codex_later(v["issued"], issued):
                    return True, [], []
                need.append(m)
        kept = _heard("codex")
        return False, need, [m for m, v in infos.items() if v is None and (kept.get(m, g) == g or m == g)]
    done, need, away = look()
    failed = []
    if need and not done:
        sent = _account_push(need, None, ("codex",), 15)
        done = look()[0]
        failed = [m for (m, _), r in sent.items() if not r.get("ok")]
    notes = _codex_notes()
    given = notes.get("given") or {}    # those that got it and are only off now; one that answered was looked at above
    # A sign-in that never was on another machine is nobody else's to lose
    if done or given.get("copy") == copy and set(given.get("to") or []) & set(away) or not failed and (g not in (notes.get("shared") or []) or not need and not away):
        return ""
    names = ", ".join(sorted(need + away))
    return (f"The newest copy of this ChatGPT sign-in is only on this machine, and {names} may still need it. Try again when that machine answers."
            + (" Or end the sign-in on every machine: codex logout" if signing_out else ""))


def codex_promise(req):
    """Another machine wants to renew this person's ChatGPT sign-in: {"ok": True} when this one doesn't, and won't meanwhile."""
    no = {"ok": False, "error": "not now"}
    if not isinstance(req, dict) or type(req.get("issued")) is not int or not sb.BOX_NAME_RE.fullmatch(str(req.get("from"))):
        return no
    with _account_work(("codex",), wait=0) as got:
        text = account_read("codex")
        if not got or text and _who("codex", text) == req.get("who") and (_codex_times(text)[0] or 1 << 40) > req["issued"]:
            return no       # busy itself, or it has a later one
        _codex_note(promised={"to": str(req["from"]), "until": int(time.time()) + PROMISE})
        return {"ok": True}


def _codex_all_agree(text):
    """True only when every linked machine answered, none of this group has an older treehouse, and all that have this account
    said that they don't renew it. The first name in the group is the one that does. _account_work holds."""
    me, g, who, issued = me_box(), account_group("codex"), _who("codex", text), _codex_times(text)[0]
    infos = ask_linked(_linked(), 15)
    _settle_groups(infos)
    if not who or not issued or not infos or any(v is None for v in infos.values()) or not _group_sure("codex") or account_group("codex") != g:
        return False
    ask, mates = [], []
    for m, v in infos.items():
        v = v.get("codex") or {}
        same = str(v.get("group")) == g
        if same and ("issued" not in v or v.get("sure") is not True):
            return False
        if v.get("who") == who:
            if v.get("issued") is None or v["issued"] > issued:
                return False
            ask.append(m)
            mates += [m] if same else []
    if not mates or min(mates) < me:
        return False
    req = json.dumps({"from": me, "who": who, "issued": issued})
    said = _at_once(lambda m: fed_send_json(m, "box _portal account-renew-ok codex", req, timeout=20), ask)
    return all(r.get("ok") is True for r in said.values())


@contextlib.contextmanager
def _unbroken():
    """Stopping the unit (a restart of the machine) must not lose a sign-in that was renewed but not saved yet."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    was = {n: signal.signal(n, signal.SIG_IGN) for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        yield
    finally:
        for n, h in was.items():
            signal.signal(n, h)


def _codex_renew():
    """Codex renews its own sign-in and saves it. True when it did."""
    version = file_version(CODEX_AUTH)
    with _codex_server(RENEW_LIMIT) as server:
        if server:
            send, answers = server
            send({"id": 3, "method": "account/read", "params": {"refreshToken": True}})
            next((d for d in answers if d.get("id") == 3), None)    # what it says doesn't matter: the file does
    return file_version(CODEX_AUTH) != version


def _codex_needs(text):
    """Is there something for codex_pass to do? (rejected, brought along from another group, or near its end)"""
    end, ahead = _codex_end(text)
    return not saved_sign_in(CODEX_AUTH) or _is_stale("codex") or end - time.time() <= max(ahead, START_ROOM)


def codex_tick():
    """The work itself is a unit of its own: nobody's deadline ends it."""
    text = account_read("codex")
    if not text or not _codex_needs(text):
        return codex_due()
    codex_due(None if saved_sign_in(CODEX_AUTH) else time.time())
    sctl("start", "--no-block", CODEX_UNIT + "-renew.service", capture=True)


def codex_start():
    """Codex starts here with an old copy: a newer one from the group gets a moment to arrive. Never renews: Codex does that itself."""
    version = file_version(CODEX_AUTH)
    until = time.monotonic() + START_WAIT
    codex_due(time.time() + 60)     # not every start within a minute waits
    sctl("start", "--no-block", CODEX_UNIT + "-renew.service", capture=True)
    while file_version(CODEX_AUTH) == version and time.monotonic() < until:
        time.sleep(0.1)


def codex_pass():
    """The unit: take the group's newer sign-in, or renew this one long before its end, for all."""
    text = account_read("codex")
    if not text or not _codex_needs(text):
        return
    infos = ask_linked(sorted(fed_peers()), 15)
    if _is_stale("codex") and any(v and str((v.get("codex") or {}).get("group")) == account_group("codex")
                                  and _shared_before("codex", text, v["codex"], codex_observe()) for v in infos.values()):
        with sb.file_lock(ACCOUNTS_CONF + ".lock"):
            _not_stale("codex")     # the new group is on this very sign-in: the later one counts, wherever it is
        account_push(sorted(infos), keys=("codex",))
    if codex_fetch(infos):
        return
    end, ahead = _codex_end(text)
    version, notes = file_version(CODEX_AUTH), _codex_notes()
    tried, promised = notes.get("tried") or {}, notes.get("promised") or {}
    if not START_ROOM < end - time.time() <= ahead or not saved_sign_in(CODEX_AUTH) or _is_stale("codex") \
            or promised.get("until", 0) > time.time() \
            or tried.get("version") == version and time.time() - tried.get("at", 0) < RENEW_AGAIN:
        return
    with _account_work(("codex",), wait=0) as got, _unbroken():
        if not got or account_read("codex") != text or not _codex_all_agree(text):
            return
        if _codex_renew():
            codex_observe()
            _account_push(_linked(), None, ("codex",), 30)
            return codex_due()
    _codex_note(tried={"version": version, "at": int(time.time())})
    ask_tool("codex")       # used up elsewhere, or only no connection: every list says which


def codex_changed():
    """auth.json changed: to the group at once, before anyone uses an old copy."""
    for _ in range(3):
        version = file_version(CODEX_AUTH)
        codex_observe()
        if not version:
            with sb.file_lock(ACCOUNTS_CONF + ".lock"):
                _not_stale("codex")     # whatever comes next was made here
            return codex_due(off=True)
        account_push(sorted(fed_peers()), keys=("codex",), wait=120)
        if file_version(CODEX_AUTH) == version:
            break
    codex_due()


CODEX_UNIT = "treehouse-codex-sign-in"
_CODEX_SERVICE = ["Type=oneshot", "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin"]
CODEX_UNITS = {
    ".path": ["[Unit]", "Description=Sends a renewed ChatGPT sign-in to this person's machines", "",
              "[Path]", "PathChanged=%h/.codex/auth.json", "", "[Install]", "WantedBy=paths.target", ""],
    ".service": ["[Unit]", "Description=Sends a renewed ChatGPT sign-in to this person's machines", "StartLimitIntervalSec=0", "",
                 "[Service]", *_CODEX_SERVICE, "ExecStart=/usr/local/bin/box _portal account-changed codex", "TimeoutStartSec=300", ""],
    # nothing stops it halfway: no time limit, and a Codex that is still saving outlives it
    "-renew.service": ["[Unit]", "Description=Renews the ChatGPT sign-in this person's machines share", "StartLimitIntervalSec=0", "",
                       "[Service]", *_CODEX_SERVICE, "ExecStart=/usr/local/bin/box _portal account-renew codex",
                       "TimeoutStartSec=infinity", "TimeoutStopSec=120", "KillMode=process", ""]}


def codex_watch():
    """Notice a renewal the moment Codex saves it. The tick repairs this and covers whatever it misses."""
    changed = False
    os.makedirs(UNIT_DIR, exist_ok=True)
    for ext, lines in CODEX_UNITS.items():
        path, body = os.path.join(UNIT_DIR, CODEX_UNIT + ext), "\n".join(lines)
        if fed_read(path) != body:
            _write(path, body, 0o644)
            changed = True
    if changed:
        sctl("daemon-reload", capture=True)
    if changed or sctl("is-active", CODEX_UNIT + ".path", capture=True).returncode:
        sctl("reset-failed", CODEX_UNIT + ".path", capture=True)
        sctl("enable", "--now", CODEX_UNIT + ".path", capture=True)


def tmux(*args):
    return subprocess.run(["tmux", "-L", LOGIN_SOCK, *args], env=user_env(),
                          capture_output=True, text=True, timeout=20)


def login_screen(key):
    return tmux("capture-pane", "-p", "-J", "-S", "-300", "-t", key).stdout


def gh_finish():
    """After a GitHub login: git credential helper + a git identity if none is set."""
    env = user_env()
    subprocess.run(["gh", "auth", "setup-git"], env=env, capture_output=True, timeout=30)
    name, email = git_ident()
    if name and email:
        return
    r = subprocess.run(["gh", "api", "user", "--jq", '[.id, .login, .name // ""] | @tsv'],
                       env=env, capture_output=True, text=True, timeout=30)
    try:
        uid, login, full = r.stdout.rstrip("\n").split("\t")
    except ValueError:
        return
    if not name:
        subprocess.run(["git", "config", "--global", "user.name", full or login])
    if not email:
        subprocess.run(["git", "config", "--global", "user.email", f"{uid}+{login}@users.noreply.github.com"])


def t3_json(args, env=None, timeout=60):
    """Run `t3 ARGS --json` against this account's T3 and parse the output; None on any trouble."""
    host, port, tenv = t3_env()
    r = subprocess.run(["t3", *args, "--json"], env=dict(user_env(), **t3_live_env(host, tenv), **(env or {})),
                       capture_output=True, text=True, errors="replace", timeout=timeout)
    try:
        return json.loads(r.stdout) if r.returncode == 0 else None
    except ValueError:
        return None


def mark_setup_done(key):
    """A browser login to an AI worked: the friend is set up, so SSH logins show `box status`, not the welcome."""
    if key == "gh":
        return
    try:
        os.makedirs(os.path.join(HOME, ".sharedbox"), exist_ok=True)
        open(os.path.join(HOME, ".sharedbox", "setup-done"), "a").close()
    except OSError:
        pass


def portal_login_start(key, console=False):
    label, cmd, paste = PORTAL_LOGINS[key]
    if not shutil.which(cmd[0]):
        return {"ok": False, "error": f"{label} isn't installed on this machine. Ask the owner."}
    # never let a saved sign-in that no longer works block signing in again: ask the tool. Claude counts as signed in
    # only with the one-year token: an ordinary `claude auth login` (~/.claude/.credentials.json) is never copied to
    # the other machines.
    signed_in = portal_logged_in(key, fresh=True)
    if key == "claude" and not console:
        signed_in = account_read(key) and saved_sign_in(CLAUDE_TOKEN)
    if signed_in:
        if key == "gh":
            gh_finish()
        mark_setup_done(key)
        return {"ok": True, "done": True}
    if key == "claude" and console:  # an Anthropic Console (API billing) account: the normal login
        cmd = ["claude", "auth", "login", "--console"]
    tmux("kill-session", "-t", key)
    # keep the pane around after the login exits so its last words can be read
    # gh asks extra y/n questions when it has a terminal; with no terminal it just prints the code
    run = '"$@" </dev/null 2>&1 | cat' if key == "gh" else '"$@"'
    wrapped = ["sh", "-c", run + '; echo "[login exited $?]"; sleep 300', "sh", *cmd]
    tm = ["tmux", "-L", LOGIN_SOCK, "new-session", "-d", "-s", key, "-x", "250", "-y", "60", "--", *wrapped]
    # a scope under the user's own systemd keeps it alive after the (root-run) caller exits
    r = subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no", "--", *tm],
                       env=user_env(), capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        subprocess.run(tm, env=user_env(), capture_output=True, timeout=30)
    deadline = time.time() + 25
    while time.time() < deadline:
        time.sleep(1)
        screen = login_screen(key)
        urls = sbconnect.screen_urls(screen)  # Claude hard-wraps its long sign-in link
        codes = [] if paste else DEVICE_CODE_RE.findall(screen)
        if urls and (paste or codes):
            return {"ok": True, "url": urls[0], "code": codes[0] if codes else None, "paste": paste}
        if "[login exited" in screen:
            if login_finished(key):
                mark_setup_done(key)
                return {"ok": True, "done": True}
            break
    err = f"{label} login didn't start: " + tail(login_screen(key))
    tmux("kill-session", "-t", key)  # don't leave a half-started login running
    return {"ok": False, "error": err}


def portal_login_code(key, code):
    code = (code or "").strip()
    if not PASTE_RE.fullmatch(code):
        return {"ok": False, "error": "that code doesn't look right; copy it again from the browser"}
    if tmux("has-session", "-t", key).returncode != 0:
        return {"ok": False, "error": "that login expired; start it again"}
    tmux("send-keys", "-t", key, "-l", "--", code)
    tmux("send-keys", "-t", key, "Enter")
    return portal_login_wait(key, 30)


CLAUDE_TOKEN = os.path.join(HOME, ".config", "treehouse", "claude-token")


def save_claude_token(token, mtime=None):
    """Keep a `claude setup-token` token where the claude shim reads it (0600). True if it changed."""
    if not CLAUDE_TOKEN_RE.fullmatch(token or ""):
        return False
    if fed_read(CLAUDE_TOKEN).strip() == token:
        return False
    os.makedirs(os.path.dirname(CLAUDE_TOKEN), mode=0o700, exist_ok=True)
    tmp = CLAUDE_TOKEN + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(token + "\n")
    if mtime:
        os.utime(tmp, (mtime, mtime))
    os.replace(tmp, CLAUDE_TOKEN)
    return True


def claude_token_from_screen(key="claude"):
    """setup-token prints the token once, after the pasted code: take it off the login screen (it fits on one
    250-column line; joining lines could glue the next word onto it)."""
    m = CLAUDE_TOKEN_RE.search(login_screen(key))
    if m and save_claude_token(m.group(0)):
        fed_nudge()
    return bool(m)


def claude_console_session():
    """Is the running Claude sign-in an Anthropic Console login (`claude auth login --console`), not setup-token?"""
    return "--console" in tmux("display-message", "-p", "-t", "claude", "#{pane_start_command}").stdout


def login_finished(key):
    """Has this sign-in finished? Claude's setup-token: only once it printed its token. Checking
    ~/.claude/.credentials.json would end a new sign-in on a machine signed in the ordinary way before its token
    appears (and lose it: the code is single-use), and call a failed one (wrong or expired code) signed in. An
    Anthropic Console login prints no token: it is done once its sign-in is saved (start only runs it when there
    was none)."""
    if key == "claude" and tmux("has-session", "-t", key).returncode == 0:
        return portal_logged_in(key) if claude_console_session() else claude_token_from_screen()
    return portal_logged_in(key)


def portal_login_wait(key, seconds):
    label = PORTAL_LOGINS[key][0]
    if key in ("claude", "codex") and tmux("has-session", "-t", key).returncode != 0 and file_version(sign_in_path(key)):
        result = ask_tool(key)
        if result is False:
            return {"ok": False, "state": "rejected", "error": f"{label} rejected the saved sign-in. Sign in again: box login {key}"}
        if result is None:
            return {"ok": False, "state": "unverified", "error": f"Couldn't verify the saved {label} sign-in. Try again: box login {key} --check"}
        if key == "claude" and claude_other_copy():
            return {"ok": False, "state": "other-copy", "error": "The shared Claude sign-in works, but `claude` here starts "
                    f"another copy of Claude Code ({CLAUDE_FIRST.replace(HOME, '~', 1)}) that doesn't use it. To start the "
                    "machine's own instead: box login claude --fix (the other copy is kept)"}
        return {"ok": True, "done": True}
    deadline = time.time() + seconds
    while time.time() < deadline:
        if login_finished(key):
            if key == "gh":
                gh_finish()
            if key == "t3connect":
                # T3 links "on next start": restart this account's T3 Code so its relay comes up
                sctl("restart", "--no-block", T3_UNIT, capture=True)
            if key in ("codex", "antigravity"):
                with sb.file_lock(ACCOUNTS_CONF + ".lock"):
                    _not_stale(key)     # made here, not brought along from another group
            if key in ("gh", "t3connect", "codex", "antigravity"):
                fed_nudge()  # the other machines: copy GitHub, offer the T3 app there too
            tmux("kill-session", "-t", key)
            mark_setup_done(key)
            return {"ok": True, "done": True}
        if "[login exited" in login_screen(key):
            break
        time.sleep(1)
    screen = login_screen(key)
    if login_finished(key):
        mark_setup_done(key)
        return {"ok": True, "done": True}
    if "[login exited" in screen:  # it's over (failed or cancelled): clean it up; a pending one keeps waiting
        tmux("kill-session", "-t", key)
    return {"ok": False, "error": f"{label} login hasn't finished: " + tail(screen)}


T3_PROJECT_DIR = "~/"
T3_PROJECT_DIR_MARK = os.path.join(HOME, ".sharedbox", "t3-project-dir-home")
