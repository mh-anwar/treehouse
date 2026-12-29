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
    """Codex's own server on the saved sign-in: (send, answers), or None when it doesn't start. Gone after `limit` seconds."""
    env = {k: v for k, v in user_env().items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
    env.update(CODEX_HOME=os.path.dirname(CODEX_AUTH), TREEHOUSE_CODEX_CHECKED="1")   # its launcher would ask us again
    try:
        p = subprocess.Popen(["codex", "app-server"], env=env, cwd="/", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True)
    except OSError:
        yield None
        return

    def stop():  # the whole group: the command is a wrapper around the real program
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def send(*messages):
        for m in messages:
            p.stdin.write(json.dumps(m) + "\n")
        p.stdin.flush()
    timer = threading.Timer(limit, stop)
    timer.start()
    try:
        up = True
        try:
            send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "treehouse", "version": "1"}}}, {"method": "initialized"})
        except OSError:     # it ended before it listened
            up = False
        yield (send, (_answer((0, line, "")) for line in p.stdout)) if up else None
    except OSError:
        pass
    finally:
        timer.cancel()
        stop()
        try:
            p.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            p.stdout.close()
            p.wait(timeout=2)


def codex_dead():
    """`codex login status` only reads the file. Reading the plan's limits goes to ChatGPT and uses nothing up."""
    end = _codex_times(fed_read(CODEX_AUTH))[1]
    # near its end Codex renews first: stopping it in the middle would lose the renewed sign-in
    with _codex_server(RENEW_LIMIT if end and end < time.time() + 600 else ASK_LIMIT) as server:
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
    with sb.file_lock(ACCOUNTS_CONF + ".lock"):
        _set_account_group(key, f"{me_box()}-{time.time_ns() % 1000000000}")
        return _logout_files(key)


def _logout_files(key):
    files = {"claude": [os.path.join(HOME, ".claude", ".credentials.json"), CLAUDE_TOKEN],
             "codex": [os.path.join(HOME, ".codex", "auth.json")], "antigravity": [AGY_TOKEN]}[key]
    with _codex_file() if key == "codex" else contextlib.nullcontext():
        for f in files:
            try:
                os.unlink(f)
            except FileNotFoundError:
                pass
    if key == "codex":
        _codex_note(had="", ended=0)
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


def account_age(key):
    """How new this machine's sign-in is (seconds since the epoch), 0 without one. Right after a machine moves group
    its sign-in counts as the oldest (the group's own wins) until it changes. Codex: its last_refresh."""
    path = ACCOUNT_FILES[key]
    try:
        mt = int(os.path.getmtime(path))
    except OSError:
        return 0
    stale = (_accounts_conf().get("stale") or {}).get(key)
    if stale and stale == _file_hash(path):
        return 1
    if key == "codex":
        try:
            with open(path) as f:
                return _codex_refresh(f.read(ACCOUNT_MAX + 1)) or mt
        except OSError:
            return mt
    return mt


def set_account_group(key, g):
    """Move this machine to group g ("" = shared) for one provider."""
    with sb.file_lock(ACCOUNTS_CONF + ".lock"):
        _set_account_group(key, g)


def _set_account_group(key, g):
    conf = _accounts_conf()
    old = account_group(key, conf)
    conf.setdefault("groups", {})[key] = g
    if g != old:
        conf.setdefault("stale", {})[key] = _file_hash(ACCOUNT_FILES[key])
    os.makedirs(os.path.dirname(ACCOUNTS_CONF), mode=0o700, exist_ok=True)
    sb.write_json(ACCOUNTS_CONF, conf, mode=0o600)
    if key == "codex":
        _codex_note(had="", ended=0, others=[])     # chosen now: whatever was ended or refused before no longer counts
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
    set_account_group("claude", g)


def claude_own(on):
    """Signed in or out for this machine only: it leaves the shared group (a named group it's in is kept when
    signing in, so a new sign-in there reaches the machines sharing it)."""
    if on and (not claude_group() or not os.path.exists(CLAUDE_TOKEN)):
        set_claude_group(me_box())


def claude_token_info():
    """For machines on an older treehouse (they ask only about Claude)."""
    g = claude_group()
    return {"ok": True, "mtime": account_age("claude"), "own": bool(g), "group": g}


def accounts_info():
    """Every provider's group and how new its sign-in is here (never the sign-in itself)."""
    accounts = {k: {"group": account_group(k), "age": account_age(k)} for k in ACCOUNT_FILES}
    for key in ("claude", "codex"):
        accounts[key]["state"] = sign_in_state(key)
    accounts["codex"]["renewing"] = codex_renewing()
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
    age = req["age"]
    current = account_age(key)
    keep_named_group(key, req.get("group"))
    if req.get("group") != account_group(key) or age <= max(1, current) or age > time.time() + 600:
        return {"ok": True, "kept": True}
    if not account_valid(key, req.get("text")):
        return {"ok": False, "error": "bad sign-in"}
    if key == "codex":
        refreshed = _codex_refresh(req["text"])
        if refreshed != age and (refreshed is not None or current > 1):
            return {"ok": True, "kept": True}  # never replace a rotation with a copy dated by its file time
        if age <= _codex_ended():
            return {"ok": True, "kept": True}  # signed out here since: only a later sign-in counts
    conf = _accounts_conf()
    if version and key != "claude" and key not in conf.get("groups", {}):
        # Upgrades can find a different subscription or an API key already in use here. Only an
        # explicit group choice may replace it. Compare locally, never publish provider IDs.
        old = account_read(key)
        if not old or not _same_subscription(key, old, req["text"]):
            if key == "codex":
                _codex_note(others=(_codex_notes().get("others") or [])[-7:] + [age])
            return {"ok": True, "kept": True, "different_account": True}
    if key == "codex" and current > 1:
        old = account_read(key)
        made, new = _codex_times(old)[0], _codex_times(req["text"])[0]
        if made and new and new < made and _same_subscription(key, old, req["text"]):
            return {"ok": True, "kept": True}  # ChatGPT's own clock decides when a machine's clock is off
    if not account_write(key, req["text"], age, expected=version):
        return {"ok": True, "kept": True}
    if (conf.get("stale") or {}).pop(key, None):
        sb.write_json(ACCOUNTS_CONF, conf, mode=0o600)
    if key == "codex":
        _codex_note(had=file_version(CODEX_AUTH), ended=0)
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


def account_push(peers, notes=None, keys=None, infos=None):
    """Copy this machine's sign-ins to the peers in the same group that have an older one (or none)."""
    mine = {}
    for k in keys or ACCOUNT_FILES:
        version = file_version(ACCOUNT_FILES[k])
        text = account_read(k)
        age = account_age(k)
        if text and age > 1 and saved_sign_in(ACCOUNT_FILES[k]):
            mine[k] = (text, account_group(k), age, version)
    if not mine:
        return
    there = {peer: v or {} for peer, v in _at_once(lambda p: (infos or {}).get(p) or peer_accounts(p), peers).items()}
    for k in mine:         # before anything is sent: who shares this one's sign-in since before
        if any(str((v.get(k) or {}).get("group")) == me_box() for v in there.values()):
            with sb.file_lock(ACCOUNTS_CONF + ".lock"):
                if keep_named_group(k, me_box()):
                    mine[k] = (mine[k][0], me_box(), *mine[k][2:])

    def send(peer):
        said = []
        for k, (text, g, age, version) in mine.items():
            v = there[peer].get(k)
            if not v or str(v.get("group")) != g or int(v.get("age") or 0) >= age:
                continue
            if account_group(k) != g or file_version(ACCOUNT_FILES[k]) != version:
                continue  # the sign-in changed during SSH discovery, retry on the next pass
            if v.get("old"):  # an older treehouse: its own Claude-only call
                r = fed_send_json(peer, "box _portal claude-token-put",
                                    json.dumps({"token": text.strip(), "mtime": age, "group": g}), timeout=60)
            else:
                r = fed_send_json(peer, "box _portal account-put",
                                    json.dumps({"key": k, "text": text, "age": age, "group": g}), timeout=60)
            if r.get("different_account"):
                said.append(f"{peer} kept a different {ACCOUNT_LABELS[k]} sign-in. Sign out there and choose Shared account to replace it.")
            elif r.get("ok") and not r.get("kept"):
                said.append(f"{ACCOUNT_LABELS[k]} sign-in copied to {peer}")
        return said
    for said in _at_once(send, peers).values():
        if notes is not None:
            notes.extend(said)


def claude_push(peers, notes=None):
    account_push(peers, notes, keys=("claude",))


ACCOUNT_LABELS = {"claude": "Claude", "codex": "ChatGPT", "antigravity": "Google (Antigravity)"}


def account_groups(key):
    """{machine: {"group", "signed_in", "age"}} for one provider, this machine and every connected one, asked now."""
    here = me_box()
    age = account_age(key)
    out = {here: {"group": account_group(key), "signed_in": portal_logged_in(key), "age": age}}
    if key in ("claude", "codex"):
        out[here]["state"] = sign_in_state(key)
    for peer in sorted(fed_peers()):
        v = (peer_accounts(peer) or {}).get(key)
        if v is not None:
            out[peer] = {"group": str(v.get("group") or ""), "signed_in": bool(v.get("age")),
                         "age": int(v.get("age") or 0), "old": bool(v.get("old"))}
            if key in ("claude", "codex"):
                state = v.get("state")
                if state not in ("verified", "saved", "missing", "rejected"):
                    state = "saved" if v.get("age") else "missing"
                out[peer].update(state=state, signed_in=state in ("saved", "verified"))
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
    elif choice == "none":  # a group of its own: named after it, unless others already use that name
        g = box if not any(v["group"] == box for m, v in groups.items() if m != box) else \
            f"{box}-{int(time.time()) % 100000}"
    elif choice in groups and choice != box:
        g = groups[choice]["group"]
    else:
        return {"ok": False, "error": f"say all, none or the name of another machine ({', '.join(sorted(groups))})"}
    if box == here:
        set_account_group(key, g)
    elif groups[box].get("old"):
        r = fed_send_json(box, f"box _portal claude-group-set {shlex.quote(g or '-')}", timeout=60)
    else:
        r = fed_send_json(box, f"box _portal account-group-set {key} {shlex.quote(g or '-')}", timeout=60)
    if box != here and not r.get("ok"):
        return {"ok": False, "error": str(r.get("error") or f"{box} didn't answer.")[:300]}
    if groups[box]["group"] != g:
        groups[box]["group"], groups[box]["age"] = g, min(groups[box]["age"], 1)
    # the newest sign-in in that group copies itself to the rest now (here, or by asking the machine that has it)
    holders = sorted((v["age"], m) for m, v in groups.items() if v["group"] == g and v["age"] > 1 and v.get("state") != "rejected")
    src = holders[-1][1] if holders else ""
    if src == here:
        account_push([m for m in groups if m != here], keys=(key,))
    elif src:
        fed_send_json(src, f"box _portal account-push {key}", timeout=300)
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
    elif src and src != box:
        msg += f" Its sign-in was copied from {src}."
    elif not src and groups[box]["signed_in"]:
        msg += f" It keeps the sign-in it has; sign out of {label} on {box} and in again to use another account."
    elif not src:
        msg += f" Nobody there is signed in yet: sign in to {label} on {box}."
    return {"ok": True, "message": msg, "groups": {m: v["group"] for m, v in groups.items()}}


def account_tick():
    """From the janitor's tick, about every 10 minutes: copy ChatGPT / Google sign-ins to the machines sharing them, for
    whoever missed it when it changed, and renew the ChatGPT one in time. Claude goes with the link pass."""
    if len(sb.boxes(CFG)) < 2:
        return codex_due(off=True)
    peers = (sb.read_json(FED_STATE, {}) or {}).get("peers") or {}
    keys = [k for k in ("codex", "antigravity") if account_read(k) and any(  # someone shares it (as last seen)
        isinstance(v, dict) and (v.get("account_groups") or {}).get(k, "") == account_group(k) for v in peers.values())]
    codex_ended_here()
    if keys:
        account_push(sorted(fed_peers()), keys=keys)
    if "codex" in keys:
        codex_watch()
        codex_fresh()
    else:
        codex_due(off=True)


# ---------- one ChatGPT sign-in, many machines ----------
#
# How Codex 0.180.0 renews (codex-rs/login/src/auth/manager.rs): in the last 5 minutes of the access token's life, or when
# ChatGPT answers 401. Right before, it reads auth.json again and takes a newer one of the same account instead. The refresh
# token works once: a second machine that sends it gets "already used", keeps the old sign-in, and takes a newer file at its
# next request, without a restart. All copies end at the same moment, so every busy machine would renew in the same minutes.
# Hence: 1. one machine renews long before (codex_fresh), 2. a changed file goes out at once (codex_watch), 3. a start with
# an old copy, and a rejected sign-in, ask the group first (codex_fresh, codex_fetch). `codex login` and `codex logout` end
# the old sign-in at ChatGPT, for every machine.

RENEW_AHEAD = 86400     # at most this long before the end; a quarter of its life when that is shorter
RENEW_LIMIT = 60        # Codex itself gives up after 45 s
RENEW_AGAIN = 3600      # after one that didn't work
CODEX_LIFE = 8 * 86400  # Codex's own rule for a sign-in that doesn't say when it ends
START_ROOM = 600        # a start with less than this left asks the group first
CODEX_NOTES = os.path.join(HOME, ".sharedbox", "codex-sign-in.json")    # had, ended, others, tried; never the sign-in
CODEX_CLAIM = os.path.join(HOME, ".sharedbox", "codex-renewing")
CODEX_DUE = os.path.join(HOME, ".sharedbox", "codex-due")       # from when a start asks first; codex's launcher reads it
ASKING, RENEWING = 1, 2


def _write(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        f.write(text)
        os.fchmod(f.fileno(), mode)
    os.replace(tmp, path)


def _codex_times(text):
    """(made, ends) of a saved sign-in by ChatGPT's clock, None for what it doesn't say."""
    try:
        claims = _jwt_claims(json.loads(text)["tokens"]["access_token"])
    except (ValueError, KeyError, TypeError):
        return None, None
    return tuple(int(v) if type(v) in (int, float) and 0 < v < 1 << 40 else None for v in (claims.get("iat"), claims.get("exp")))


def _codex_end(text):
    """(when it ends, how long before that the group renews it)"""
    made, end = _codex_times(text)
    if not end:
        return (_codex_refresh(text) or int(time.time())) + CODEX_LIFE, RENEW_AHEAD
    return end, min(RENEW_AHEAD, max(0, end - made) // 4) if made else RENEW_AHEAD


def _codex_file():
    """Codex's own lock on auth.json: neither side replaces the file while the other is at it."""
    path = os.path.realpath(CODEX_AUTH)
    return sb.file_lock(path + ".lock", wait=5, poll=0.02) if os.path.isdir(os.path.dirname(path)) else contextlib.nullcontext()


def _codex_notes():
    d = sb.read_json(CODEX_NOTES, {})
    return d if isinstance(d, dict) else {}


def _codex_note(**changes):
    os.makedirs(os.path.dirname(CODEX_NOTES), exist_ok=True)
    with sb.file_lock(CODEX_NOTES + ".lock", wait=5):
        old = _codex_notes()
        new = {k: v for k, v in dict(old, **changes).items() if v}
        if new != old:
            sb.write_json(CODEX_NOTES, new, mode=0o600)


def _codex_ended():
    """When this machine's sign-in was ended with `codex logout` (or its file removed), 0 when it wasn't."""
    version, notes = file_version(CODEX_AUTH), _codex_notes()
    if version:
        if notes.get("had") != version or notes.get("ended"):
            _codex_note(had=version, ended=0)
        return 0
    if notes.get("had"):
        _codex_note(had="", ended=int(time.time()))
        return int(time.time())
    return notes["ended"] if type(notes.get("ended")) is int else 0


def codex_ended_here():
    with sb.file_lock(ACCOUNTS_CONF + ".lock"):     # not while a copy is being put in place
        return _codex_ended()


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


def codex_renewing():
    """0, ASKING (about to) or RENEWING, on this machine."""
    try:
        if time.time() - os.path.getmtime(CODEX_CLAIM) > 2 * RENEW_LIMIT:
            return 0  # that program is gone
        return int(fed_read(CODEX_CLAIM).strip() or 0)
    except (OSError, ValueError):
        return 0


def codex_mates():
    """{machine: what it says about its ChatGPT sign-in} for those in this one's group that answer now."""
    if len(sb.boxes(CFG)) < 2:
        return {}
    g, out = account_group("codex"), {}
    for peer, v in _at_once(lambda p: peer_accounts(p, timeout=15), sorted(fed_peers())).items():
        v = (v or {}).get("codex")
        if v and str(v.get("group")) == g:
            out[peer] = dict(v, age=v["age"] if type(v.get("age")) is int else 0,
                             renewing=v["renewing"] if type(v.get("renewing")) is int else None)
    return out


def _codex_newer(mates):
    """Those with a newer sign-in of this account, newest first. One this machine refused as another account isn't."""
    mine, others = account_age("codex"), _codex_notes().get("others") or []
    return sorted((m for m, v in mates.items() if v["age"] > max(1, mine) and v["age"] not in others and v.get("state") != "rejected"),
                  key=lambda m: -mates[m]["age"])


def codex_fetch(mates=None):
    """Have a machine of the group with a newer ChatGPT sign-in send it here now. True when this one's changed."""
    version = file_version(CODEX_AUTH)
    if not version:
        return False    # signed out here: nobody asks for it back
    for peer in _codex_newer(codex_mates() if mates is None else mates)[:3]:
        fed_send_json(peer, f"box _portal account-push codex {shlex.quote(me_box())}", timeout=30)
        if file_version(CODEX_AUTH) != version:
            return True
    return file_version(CODEX_AUTH) != version


def _codex_arrives(version, until):
    """Wait for the sign-in another machine is renewing right now. False once nobody is and none came."""
    while time.monotonic() < until:
        for _ in range(4):
            if file_version(CODEX_AUTH) != version:
                return True
            time.sleep(0.5)
        if not any(v["renewing"] for v in codex_mates().values()):
            break
    return file_version(CODEX_AUTH) != version


@contextlib.contextmanager
def _codex_claim():
    """Say to the group that this machine renews: yields a function that changes how far it is."""
    def say(phase):
        _write(CODEX_CLAIM, f"{phase}\n")
    say(ASKING)
    try:
        yield say
    finally:
        try:
            os.unlink(CODEX_CLAIM)
        except FileNotFoundError:
            pass


def _codex_my_turn(me):
    """This machine says it is about to renew. True when no other one does. Whoever is already renewing goes first, then the
    first name; one that comes later sees this one and waits, so two never go together."""
    for _ in range(15):
        mates = codex_mates()
        busy = {m: v["renewing"] for m, v in mates.items() if v["renewing"]}
        if _codex_newer(mates) or any(p == RENEWING or m < me for m, p in busy.items()):
            return False
        if not busy:
            return True
        time.sleep(1)
    return False


@contextlib.contextmanager
def _unbroken():
    """Ctrl-C in the terminal that started this must not lose a sign-in that was renewed but not saved yet."""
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
    with _unbroken(), _codex_server(RENEW_LIMIT) as server:
        if server:
            send, answers = server
            send({"id": 3, "method": "account/read", "params": {"refreshToken": True}})
            next((d for d in answers if d.get("id") == 3), None)    # what it says doesn't matter: the file does
    return file_version(CODEX_AUTH) != version


def codex_fresh(starting=False):
    """Keep this machine's shared ChatGPT sign-in from running out. From the tick: near the end, one machine of the group
    renews it for all. starting: Codex starts here with an old copy, so take the group's newer one, or renew it now."""
    text, now = account_read("codex"), time.time()
    if not text or account_age("codex") <= 1:       # just moved to another group: that one's sign-in counts
        return codex_due(off=True)
    end, ahead = _codex_end(text)
    left, dead = end - now, not saved_sign_in(CODEX_AUTH)
    if left > ahead and not dead:
        return codex_due()
    os.makedirs(os.path.dirname(CODEX_CLAIM), exist_ok=True)
    try:
        with sb.file_lock(CODEX_CLAIM + ".lock", wait=20 if starting else 0):
            version = file_version(CODEX_AUTH)
            if account_read("codex") == text:
                urgent, until = starting and left < START_ROOM, time.monotonic() + 45
                # two that step back for each other try again; without a start to hold up, the next tick is soon enough
                while _codex_freshen(left, ahead, dead, urgent) == "waits" and urgent:
                    if _codex_arrives(version, until) or time.monotonic() > until:
                        break
    except TimeoutError:
        return
    text = account_read("codex")
    # still old (nobody answered): the next start asks again, but not every one within a minute
    soon = time.time() + 60
    codex_due(max(_codex_end(text)[0] - START_ROOM, soon) if text and saved_sign_in(CODEX_AUTH) else soon)


def _codex_freshen(left, ahead, dead, urgent):
    """"waits" when another machine is at it."""
    me, version = me_box(), file_version(CODEX_AUTH)
    mates = codex_mates()
    if not mates or codex_fetch(mates) or _codex_newer(mates):
        return None     # alone, Codex renews by itself; a newer one that didn't arrive yet must not be renewed past
    if any(v["renewing"] for v in mates.values()):
        return "waits"
    tried = _codex_notes().get("tried") or {}
    if dead or tried.get("version") == version and time.time() - tried.get("at", 0) < (60 if urgent else RENEW_AGAIN):
        return None
    # the first name renews; the next one only after a while, when that one can't. An older treehouse never does.
    turns = sorted([me, *(m for m, v in mates.items() if v["renewing"] is not None and v["age"] == account_age("codex"))])
    if not urgent and left > ahead - turns.index(me) * ahead / (2 * len(turns)):
        return None
    with _codex_claim() as say:
        if not _codex_my_turn(me):
            return "waits"
        say(RENEWING)
        done = file_version(CODEX_AUTH) != version or _codex_renew()
        if done:
            codex_changed()     # before the claim goes: whoever waits for it has it then
    if not done:
        _codex_note(tried={"version": version, "at": int(time.time())})
        ask_tool("codex")       # used up elsewhere, or only no connection: every list says which
    return None


def codex_changed():
    """auth.json changed: to the group at once, before anyone uses an old copy."""
    for _ in range(3):
        version = file_version(CODEX_AUTH)
        codex_ended_here()
        if not version:
            return codex_due(off=True)
        account_push(sorted(fed_peers()), keys=("codex",))
        if file_version(CODEX_AUTH) == version:
            break
    codex_due()


CODEX_UNIT = "treehouse-codex-sign-in"
CODEX_UNITS = {
    ".path": ["[Unit]", "Description=Sends a renewed ChatGPT sign-in to this person's machines", "",
              "[Path]", "PathChanged=%h/.codex/auth.json", "", "[Install]", "WantedBy=paths.target", ""],
    ".service": ["[Unit]", "Description=Sends a renewed ChatGPT sign-in to this person's machines", "StartLimitIntervalSec=0", "",
                 "[Service]", "Type=oneshot", "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin",
                 "ExecStart=/usr/local/bin/box _portal account-changed codex", "TimeoutStartSec=300", ""]}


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
