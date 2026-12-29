#!/usr/bin/python3 -I
"""Report a treehouse bug upstream (to the treehouse GitHub repo), from any agent on any machine.

  python3 lib/sbreport.py "what you ran, what happened, what you expected" [--log FILE] [--title T]
                          [--dry-run] [--send]
  box report-bug ...      the same, once treehouse is installed

Stdlib only and runnable from a fresh clone, because install failures are the bugs that matter most.

What leaves the machine: the description, the last lines of --log, and the treehouse version, distro, kernel,
Python and systemd versions. Reports are public, so before anything is sent the text is scrubbed. Replaced with
placeholders: machine and account names, people's names, GitHub sign-ins, project names (in paths, in folder names made
from paths, and on their own), IP and MAC addresses, emails, phone numbers, Tailscale names, the domains in
sharedbox.conf, everything lib/sbsecrets.py knows as a key, token or password, and the exact secrets in this account's
own credential and .env files.

How it's sent (UPSTREAM_ISSUES in /etc/sharedbox/sharedbox.conf):
  auto (default)  `gh issue create` when the GitHub CLI is signed in; otherwise a prefilled link to open
  ask             print the report and stop; re-run with --send once the human said yes
  off             print the report only (nothing is ever sent)
A report says which agent filed it. `--sign-as NAME` (once per account; "" takes it back) adds on whose behalf: public too.
At most 5 reports a day per account, and the same title only once a day.
"""

import argparse
import functools
import glob
import ipaddress
import json
import os
import platform
import pwd
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.parse

UPSTREAM_REPO = "mh-anwar/treehouse"
CONF = os.environ.get("SHAREDBOX_CONF", "/etc/sharedbox/sharedbox.conf")
STATE = os.path.expanduser("~/.cache/treehouse/upstream-reports.json")
NAME_FILE = os.path.expanduser("~/.config/treehouse/report-name")   # what the person is called in reports, when they chose that
MAX_PER_DAY = 5
LOG_LINES = 80
URL_MAX = 7000   # GitHub rejects very long prefilled links

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)   # python3 -I leaves the script's own folder out
import sbsecrets  # noqa: E402   (missing: no report at all, rather than one that isn't scrubbed)


def conf():
    out = {}
    try:
        with open(CONF) as f:
            for ln in f:
                ln = ln.strip()
                if ln and not ln.startswith("#") and "=" in ln:
                    k, v = ln.split("=", 1)
                    out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def run(cmd, timeout=10):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""


def version():
    repo = os.path.dirname(HERE)
    if os.path.exists(os.path.join(repo, ".git")):   # a dir, or a file in a submodule/worktree
        rc, out = run(["git", "-C", repo, "log", "-1", "--format=%h %cs"])
        if rc == 0 and out:
            return f"{out} (checkout)"
    try:
        with open("/etc/treehouse/version") as f:   # NixOS: the running system's own word (update.json can be older)
            return f"{f.read().strip()[:40]} (installed)"
    except OSError:
        pass
    try:
        with open("/var/lib/sharedbox/update.json") as f:
            d = json.load(f)
        return f"{d.get('commit', '?')} (installed)"
    except (OSError, ValueError):
        return "not installed"


def context():
    osr = {}
    try:
        with open("/etc/os-release") as f:
            for ln in f:
                k, _, v = ln.strip().partition("=")
                osr[k] = v.strip('"')
    except OSError:
        pass
    _, sd = run(["systemctl", "--version"])
    return {
        "treehouse": version(),
        "distro": osr.get("PRETTY_NAME", "?"),
        "kernel": platform.release(),
        "arch": platform.machine(),
        "python": platform.python_version(),
        "systemd": (sd.splitlines() or ["?"])[0],
    }


# ---------- scrubbing ----------

SECRET_RES = [
    re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|xox[abpr]-[A-Za-z0-9-]{10,}|A[KS]IA[0-9A-Z]{16}|tskey-[A-Za-z0-9-]{10,})\b"),
    re.compile(r"\b[A-Fa-f0-9]{32,}\b"),
    re.compile(r"\b[A-Za-z0-9+_-]{40,}={0,2}"),   # long base64-ish runs (no "/": keeps file paths)
    re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*"),   # JWTs (each part alone is too short for the rule above)
]
# a key name that contains one of these words (GH_TOKEN, client_secret, SMTP_PASSWORD), then = or :, then the value.
# The name parts are bounded: unbounded ones backtrack cubically on "token.token.token..." (a 4000-character line took
# ~26 s).
KV_SECRET_RE = re.compile(r"(?i)\b([\w.-]{0,40}(?:password|passwd|token|secret|api[_-]?key|access[_-]?key|"
                          r"private[_-]?key)[\w.-]{0,40}+[\"']?\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)")
LINE_MAX = 2000   # characters kept per line: a report needs no more, and it bounds the scrubbing time
BEARER_RE = re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}")
URL_CRED_RE = re.compile(r"((?<![\w+.-])[a-zA-Z][\w+.-]*://)[^/\s:@]+:[^/\s@]+@")
# base64 with "/" (real keys have it): mixed case and a digit, few slashes, not starting like a path
B64_SLASH_RE = re.compile(r"(?<![\w/+.-])(?=[A-Za-z0-9+/]*[a-z])(?=[A-Za-z0-9+/]*[A-Z])(?=[A-Za-z0-9+/]*\d)"
                          r"[A-Za-z0-9+][A-Za-z0-9+/]{39,}={0,2}")
# URL_CRED_RE, EMAIL_RE and TSNET_RE start only where a run of their characters starts: from every word
# boundary they rescan the whole run, quadratic on long dotted lines
MAC_RE = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![\w:])")
GITHUB_RE = re.compile(r"(github\.com[:/])([\w.-]+)/([\w.-]+)")
EMAIL_RE = re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
IPV6_RE = re.compile(r"(?<![\w:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])")   # checked by ipaddress
TSNET_RE = re.compile(r"(?<![\w.-])[\w-]+(?:\.[\w-]+)*\.ts\.net\b")
PHONE_RE = re.compile(r"(?<![\w+])\+\d[\d ().-]{7,18}\d(?!\w)")
KEEP_IPS = {"127.0.0.1", "0.0.0.0", "255.255.255.255"}
# Project names in paths. First folders that hold projects, then the names tools make from a whole path:
# /tmp/claude-1000/-home-alice-shop, ~/.claude/projects/-home-alice-shop
_NAME = r"[^/\s:'\"`<>|;,)\]]+"
_HOLDS = r"(?:services|keep|code|projects?|src|dev|work|repos?|git|worktrees|documents|desktop|teams)"
PROJECT_PATH_RES = [
    (re.compile(rf"(\.t3/(?:worktrees|projects)/){_NAME}"), r"\1<project>"),
    (re.compile(r"(?<![\w-])-(?:home|Users|root|srv)-[\w.-]+"), "-<path>"),
    (re.compile(rf"/(?:home|Users)/{_NAME}/{_HOLDS}/{_NAME}", re.I), "/home/<user>/<project>"),
    (re.compile(rf"((?<![\w/])~/|/root/|/srv/teams/)(?:{_HOLDS}/)?(?!\.){_NAME}", re.I), r"\1<project>"),
    # a dot folder like .claude or .t3 stays: it's treehouse's or a tool's
    (re.compile(rf"/(?:home|Users)/{_NAME}(/(?![.<]){_NAME})?"),
     lambda m: "/home/<user>" + ("/<project>" if m.group(1) else "")),
]
# project folders with a name like these are ordinary words in a report; in a path they still go
PLAIN_WORDS = set("""treehouse sharedbox server servers client web website site app apps api backend frontend docs doc test tests
testing tools tool scripts script demo example examples infra config nix nixos home user users project projects path main
master build dist lib bin src code data work repo repos git github skills notes plugin plugins package packages mobile
desktop bot worker cli core common shared static public private secret machine email person box browser database backup
backups service services install installer update python node docker linux agent agents claude codex opencode""".split())


def _toplevel(home):
    """Names of this account's project folders."""
    out = set()
    for pat in ("*", "code/*", "Code/*", "projects/*", "src/*", "dev/*", "work/*", "repos/*"):
        out |= {os.path.basename(os.path.dirname(p)) for p in glob.glob(os.path.join(home, pat, ".git"))}
    for pat in (".t3/projects/*", ".t3/worktrees/*", "services/*"):
        out |= {os.path.basename(p) for p in glob.glob(os.path.join(home, pat)) if os.path.isdir(p)}
    return out


@functools.lru_cache(maxsize=4)
def account_words(home):
    """((word, placeholder), ...) of what this account can see: its projects, its people, its GitHub name, and the other
    devices and people on its tailnet."""
    words = {(n.lower(), "<project>") for n in _toplevel(home)}
    logins = set()
    try:
        with open(os.path.join(home, ".config", "gh", "hosts.yml"), errors="replace") as f:
            text = f.read()
        logins |= set(re.findall(r"(?m)^\s+user:\s*([\w-]+)\s*$", text))
        logins |= set(re.findall(r"(?m)^ {8}([\w-]+):\s*$", text))    # several sign-ins: users: NAME:
    except OSError:
        pass
    words |= {(n.lower(), "<github-name>") for n in logins if n.lower() != UPSTREAM_REPO.split("/")[0].lower()}
    _, me = run(["git", "config", "--global", "user.name"])
    people = {me} | {p.pw_gecos.split(",")[0] for p in pwd.getpwall() if p.pw_uid >= 1000}
    try:
        ts = json.loads(run(["tailscale", "status", "--json"])[1] or "{}")
        for d in [ts.get("Self") or {}, *(ts.get("Peer") or {}).values()]:
            for n in (d.get("HostName"), str(d.get("DNSName") or "").split(".")[0]):
                words.add((str(n or "").lower(), "<machine>"))
        for u in (ts.get("User") or {}).values():
            people.add(str(u.get("DisplayName") or ""))
            words.add((str(u.get("LoginName") or "").split("@")[0].lower(), "<user>"))
    except (ValueError, AttributeError, TypeError):
        pass
    words |= {(n.strip().lower(), "<person>") for n in people if " " in n.strip()}
    return tuple(w for w in words if len(w[0]) >= 3 and w[0] not in PLAIN_WORDS and w[0] != "localhost"
                 and w[0] != UPSTREAM_REPO.split("/")[0].lower())


@functools.lru_cache(maxsize=4)
def hider(home):
    """lib/sbsecrets.py's detector, knowing the exact secrets in this account's files. The key only makes its tags."""
    try:
        held = sbsecrets.held_values(home, sbsecrets.held_files(home, budget=5.0))[0]
    except Exception:  # noqa: BLE001 - an unreadable file: the known formats are still found
        held = None
    return sbsecrets.Hider(os.urandom(16), held)


def private_words(cfg):
    """(word, placeholder) pairs: this machine's names, accounts and configured domains/names, and account_words."""
    words = []
    for h in {socket.gethostname(), socket.getfqdn(), platform.node()}:
        if h and h not in ("localhost", "localhost.localdomain"):
            words.append((h.lower(), "<machine>"))
    for p in pwd.getpwall():
        if p.pw_uid >= 1000 and p.pw_name not in ("nobody", "nogroup") and len(p.pw_name) >= 2:
            words.append((p.pw_name.lower(), "<user>"))
    for key in ("PUBLIC_URL", "WEB_HOSTS", "SSH_HOST", "BOXES", "CF_OWNER_EMAILS", "BRAND", "SMTP_USER", "MAIL_TO",
                "CF_TEAM_DOMAIN", "CF_TUNNEL_ID", "CF_ACCOUNT_ID"):
        for tok in re.split(r"[\s,=]+", cfg.get(key, "")):
            tok = re.sub(r"^https?://", "", tok).strip("/").lower()
            if key == "BRAND" and tok == "treehouse":   # the product's own name, not a private one
                continue
            if len(tok) >= 3 and not IPV4_RE.fullmatch(tok):
                words.append((tok, "<configured-name>"))
    seen = {w for w, _ in words}
    words += [w for w in account_words(os.path.expanduser("~")) if w[0] not in seen]
    return sorted(set(words), key=lambda w: (-len(w[0]), w))   # longest first: a domain before its parts


def cap_line(line):
    """`line` cut to LINE_MAX characters, at a space so no part of a secret is left without the rest that marks it."""
    if len(line) <= LINE_MAX:
        return line
    head = line[:LINE_MAX].rsplit(None, 1)
    head = head[0] if len(head) > 1 else ""
    return f"{head} [{len(line) - len(head)} characters cut]"


def scrub(text, cfg=None):
    cfg = conf() if cfg is None else cfg
    text = "\n".join(cap_line(ln) for ln in text.split("\n"))
    text = sbsecrets.MARK.sub("<secret>", hider(os.path.expanduser("~")).hide(text))
    text = KV_SECRET_RE.sub(lambda m: m.group(1) + "<secret>", text)
    text = BEARER_RE.sub(lambda m: m.group(1) + " <secret>", text)
    text = URL_CRED_RE.sub(lambda m: m.group(1) + "<user>:<secret>@", text)
    for rx in SECRET_RES:
        text = rx.sub("<secret>", text)
    text = B64_SLASH_RE.sub(lambda m: "<secret>" if m.group(0).count("/") * 8 <= len(m.group(0)) else m.group(0),
                            text)
    text = GITHUB_RE.sub(lambda m: m.group(0) if f"{m.group(2)}/{m.group(3)}".lower().removesuffix(".git")
                         == UPSTREAM_REPO.lower() else m.group(1) + "<owner>/<repo>", text)
    text = EMAIL_RE.sub("<email>", text)
    text = PHONE_RE.sub("<phone>", text)
    text = MAC_RE.sub("<mac>", text)
    text = TSNET_RE.sub("<tailnet-name>", text)
    text = IPV4_RE.sub(lambda m: m.group(0) if m.group(0) in KEEP_IPS else "<ip>", text)

    def v6(m):
        try:
            ipaddress.IPv6Address(m.group(0))
            return "<ip>"
        except ValueError:
            return m.group(0)
    text = IPV6_RE.sub(v6, text)
    for rx, to in PROJECT_PATH_RES:
        text = rx.sub(to, text)
    for word, ph in private_words(cfg):
        # any case, and "-", "_" and "." count as separators: sb-alice.service, alice_db, OAKBOX.local
        text = re.sub(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", ph, text, flags=re.I)
    return text


# ---------- report ----------

def build(desc, log=None, title=None, cfg=None):
    cfg = conf() if cfg is None else cfg
    ctx = context()
    lines = []
    if log:
        try:
            with open(log, errors="replace") as f:
                lines = f.read().splitlines()[-LOG_LINES:]
        except OSError as e:
            lines = [f"(couldn't read the log: {e.strerror})"]
    title = scrub(title or desc.split("\n")[0], cfg)[:100]
    body = [signature(), "", "Personal details were removed before sending.", "", "## What happened", "", scrub(desc, cfg), "", "## Environment", ""]
    body += [f"- {k}: {v}" for k, v in ctx.items()]
    if lines:
        body += ["", f"## Log (last {len(lines)} lines)", "", "```", scrub("\n".join(lines), cfg), "```"]
    return f"[agent report] {title}", "\n".join(body) + "\n"


AGENTS = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity", "gemini": "Gemini", "opencode": "opencode",
          "cursor": "Cursor", "aider": "Aider", "goose": "Goose", "amp": "Amp"}
NAME_RE = re.compile(r"[^\W_](?:[\w .,'-]{0,58}[\w.])?")       # no links, mentions or markup


def agent():
    """The coding agent this runs under, as people know it, or ""."""
    env = os.environ
    word = env.get("AI_AGENT", "").lower() or ("claude" if env.get("CLAUDECODE") else "codex" if env.get("CODEX_THREAD_ID")
                                               or env.get("CODEX_SANDBOX") else "gemini" if env.get("GEMINI_CLI") else
                                               "opencode" if env.get("OPENCODE") else "")
    pid = os.getppid()
    for _ in range(12):
        name = next((v for k, v in AGENTS.items() if word.startswith(k)), "")
        if name or pid <= 1:
            return name
        try:
            with open(f"/proc/{pid}/stat") as f:
                st = f.read()
        except OSError:
            return ""
        word = st[st.index("(") + 1:st.rindex(")")].replace("agy", "antigravity")
        pid = int(st[st.rindex(")") + 2:].split()[1])
    return ""


def signature():
    who, name = agent(), ""
    try:
        with open(NAME_FILE) as f:
            name = f.read(200).strip()
    except (OSError, ValueError):
        pass
    if NAME_RE.fullmatch(name):
        return f"Filed by {who or 'an AI agent'} on behalf of {name}"
    return f"Filed by {who}, an AI agent." if who else "Filed by an AI agent."


def sign_as(name):
    name = name.strip()
    if name and not NAME_RE.fullmatch(name):
        return "Use a plain name: letters, digits, spaces and . , ' - only, 60 at most."
    if name:
        os.makedirs(os.path.dirname(NAME_FILE), mode=0o700, exist_ok=True)
        with open(NAME_FILE, "w") as f:
            f.write(name + "\n")
        return f"Reports from this account say: {signature()}"
    if os.path.exists(NAME_FILE):
        os.unlink(NAME_FILE)
    return f"Reports from this account name nobody: {signature()}"


def load_state():
    try:
        with open(STATE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def allowed(title, now=None):
    now = now or time.time()
    sent = [r for r in load_state().get("sent", []) if now - r.get("ts", 0) < 86400]
    if any(r.get("title") == title for r in sent):
        return False, "the same report was already sent in the last 24 hours"
    if len(sent) >= MAX_PER_DAY:
        return False, f"{MAX_PER_DAY} reports were already sent today from this account"
    return True, ""


def remember(title, where):
    d = load_state()
    sent = [r for r in d.get("sent", []) if time.time() - r.get("ts", 0) < 86400]
    sent.append({"ts": int(time.time()), "title": title, "where": where})
    try:
        os.makedirs(os.path.dirname(STATE), exist_ok=True)
        with open(STATE, "w") as f:
            json.dump({"sent": sent}, f)
    except OSError:
        pass


def gh_ready():
    return bool(shutil.which("gh")) and run(["gh", "auth", "status", "--hostname", "github.com"])[0] == 0


def prefilled_url(title, body):
    base = f"https://github.com/{UPSTREAM_REPO}/issues/new?"
    q = urllib.parse.urlencode({"title": title, "body": body})
    while len(base + q) > URL_MAX and len(body) > 200:
        body = body[: int(len(body) * 0.8)] + "\n\n(cut to fit a link)"
        q = urllib.parse.urlencode({"title": title, "body": body})
    return base + q


def send(title, body):
    """('issue', url) via gh, or ('link', prefilled url) for the human to open."""
    if gh_ready():
        with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
            f.write(body)
            path = f.name
        try:
            rc, out = run(["gh", "issue", "create", "--repo", UPSTREAM_REPO, "--title", title, "--body-file", path],
                          timeout=60)
        finally:
            os.unlink(path)
        if rc == 0 and out:
            return "issue", out.splitlines()[-1]
    return "link", prefilled_url(title, body)


def main(argv=None):
    p = argparse.ArgumentParser(prog="sbreport", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sign-as", metavar="NAME", help="from now on this account's reports say on whose behalf they are filed")
    p.add_argument("text", nargs="*", help="what you ran, what happened, what you expected")
    p.add_argument("--log", help="a log file; its last lines are attached (scrubbed)")
    p.add_argument("--title")
    p.add_argument("--dry-run", action="store_true", help="print the scrubbed report, send nothing")
    p.add_argument("--send", action="store_true", help="send even when UPSTREAM_ISSUES=ask (the human said yes)")
    a = p.parse_args(argv)
    if a.sign_as is not None:
        print(sign_as(a.sign_as))
        if not a.text:
            return 0
    if not a.text:
        p.error("say what you ran, what happened and what you expected")
    cfg = conf()
    mode = (cfg.get("UPSTREAM_ISSUES") or "auto").lower()
    title, body = build(" ".join(a.text), a.log, a.title, cfg)
    if a.dry_run or mode in ("off", "0", "no") or (mode == "ask" and not a.send):
        print(f"{title}\n\n{body}")
        if mode == "ask" and not a.dry_run:
            print("Not sent: show this to the person, and re-run with --send if they agree.")
        elif mode in ("off", "0", "no"):
            print("Not sent: reporting to the treehouse project is turned off here (UPSTREAM_ISSUES=off).")
        return 0
    ok, why = allowed(title)
    if not ok:
        print(f"Not sent: {why}. Keep working around it.")
        return 0
    kind, where = send(title, body)
    remember(title, where)
    if kind == "issue":
        print(f"Reported to the treehouse project: {where}\nThe report is public. Read it once: if it still names a "
              "person, a project or anything private, take that out with `gh issue edit` and tell the user. Keep working "
              "around the problem.")
    else:
        print("The GitHub CLI isn't signed in here, so ask the person to open this link and press Submit "
              f"(the report is already filled in, personal details removed):\n{where}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
