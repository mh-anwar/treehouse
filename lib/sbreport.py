#!/usr/bin/python3 -I
"""Report a treehouse bug upstream (to the treehouse GitHub repo), from any agent on any machine.

  python3 lib/sbreport.py "what you ran, what happened, what you expected" [--log FILE] [--title T]
                          [--dry-run] [--send]
  box report-bug ...      the same, once treehouse is installed

Stdlib only and runnable from a fresh clone, because install failures are the bugs that matter most.

What leaves the machine: the description, the last lines of --log, and the treehouse version, distro, kernel,
Python and systemd versions. Before anything is sent, the text is scrubbed: this machine's hostname, every local
account name, home paths, IPv4/IPv6 addresses, emails, Tailscale names, the domains in sharedbox.conf and anything
that looks like a token or key are replaced with placeholders.

How it's sent (UPSTREAM_ISSUES in /etc/sharedbox/sharedbox.conf):
  auto (default)  `gh issue create` when the GitHub CLI is signed in; otherwise a prefilled link to open
  ask             print the report and stop; re-run with --send once the human said yes
  off             print the report only (nothing is ever sent)
At most 5 reports a day per account, and the same title only once a day.
"""

import argparse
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
MAX_PER_DAY = 5
LOG_LINES = 80
URL_MAX = 7000   # GitHub rejects very long prefilled links

HERE = os.path.dirname(os.path.abspath(__file__))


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
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|xox[abpr]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|tskey-[A-Za-z0-9-]{10,})\b"),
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
KEEP_IPS = {"127.0.0.1", "0.0.0.0", "255.255.255.255"}


def private_words(cfg):
    """(word, placeholder) pairs: this machine's names, accounts and configured domains/names."""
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
    return sorted(set(words), key=lambda w: -len(w[0]))   # longest first: a domain before its parts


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
    # the project folder goes too (a dot folder like .claude or .t3 stays: it's treehouse's or a tool's)
    text = re.sub(r"/home/[^/\s:'\"]+(/[^./\s:'\"][^/\s:'\"]*)?", lambda m: "/home/<user>" + ("/<project>" if m.group(1)
                                                                                   else ""), text)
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
    body = ["Filed automatically by an AI agent with `sbreport.py`; personal details were removed before sending.",
            "", "## What happened", "", scrub(desc, cfg), "", "## Environment", ""]
    body += [f"- {k}: {v}" for k, v in ctx.items()]
    if lines:
        body += ["", f"## Log (last {len(lines)} lines)", "", "```", scrub("\n".join(lines), cfg), "```"]
    return f"[agent report] {title}", "\n".join(body) + "\n"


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
    p.add_argument("text", nargs="+", help="what you ran, what happened, what you expected")
    p.add_argument("--log", help="a log file; its last lines are attached (scrubbed)")
    p.add_argument("--title")
    p.add_argument("--dry-run", action="store_true", help="print the scrubbed report, send nothing")
    p.add_argument("--send", action="store_true", help="send even when UPSTREAM_ISSUES=ask (the human said yes)")
    a = p.parse_args(argv)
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
        print(f"Reported to the treehouse project: {where}\nKeep working around it.")
    else:
        print("The GitHub CLI isn't signed in here, so ask the person to open this link and press Submit "
              f"(the report is already filled in, personal details removed):\n{where}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
