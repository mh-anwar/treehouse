"""The coding agents on this account: which are installed and signed in, setup, updates, package requests."""

import argparse
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

import sbcommon as sb
from sbboxcore import BRAND, CFG, HOME, ME, archive_until_text, fmt_ts, portal_url, ports
from sbboxask import provisioner_trouble

# name, label, login command, credential files (any), api-key env vars, how-to
AGENTS = [
    ("claude", "Claude Code", ["claude"], [".claude/.credentials.json", ".config/treehouse/claude-token"],
     ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"],
     "run `claude`, pick a login method, open the URL it prints on your laptop, paste the code back, then /exit"),
    ("codex", "OpenAI Codex", ["codex", "login", "--device-auth"], [".codex/auth.json"], ["OPENAI_API_KEY"],
     "run `codex login --device-auth` and enter the code at the URL it prints"),
    ("opencode", "opencode", ["opencode", "auth", "login"], [".local/share/opencode/auth.json"], [],
     "run `opencode auth login` and pick a provider"),
    # Google's Antigravity CLI keeps its sign-in in this file when there's no desktop keyring (always, here)
    ("antigravity", "Antigravity", ["antigravity"], [".gemini/antigravity-cli/antigravity-oauth-token"], [],
     "run `antigravity`, pick Google OAuth, open the link it prints on your laptop, paste the code back"),
]


def tools():
    return (sb.read_json(sb.TOOLS_JSON, {}) or {}).get("tools", {})


def logged_in(files, envs):
    return any(saved_sign_in(os.path.join(HOME, f)) for f in files) or any(os.environ.get(e) for e in envs)


def nonempty(path):
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


# {file: the version of it whose sign-in no longer works}, from asking the tool itself (sbboxaccounts.ask_tool). A new
# sign-in rewrites the file, so the entry stops counting by itself.
SIGNED_OUT = os.path.join(HOME, ".sharedbox", "signed-out.json")


def file_version(path):
    try:
        st = os.stat(path)
    except OSError:
        return ""
    return f"{st.st_mtime_ns}:{st.st_size}" if st.st_size else ""


def saved_sign_in(path):
    """A sign-in file with something in it that isn't known to be dead. Never starts a program: pages and the login
    summary ask this often."""
    version = file_version(path)
    if not version or (sb.read_json(SIGNED_OUT, {}) or {}).get(path) == version:
        return False
    if path.endswith("/.claude/.credentials.json"):  # Claude Code keeps the file and empties a sign-in that died
        saved = sb.read_json(path, {}) or {}
        saved = saved.get("claudeAiOauth") if isinstance(saved, dict) else None
        if isinstance(saved, dict) and not (saved.get("accessToken") or saved.get("refreshToken")):
            return False
    return True


GH_HOSTS = os.path.join(HOME, ".config", "gh", "hosts.yml")


def gh_ok():
    return saved_sign_in(GH_HOSTS)


def git_ident():
    def g(k):
        r = subprocess.run(["git", "config", "--global", k], capture_output=True, text=True)
        return r.stdout.strip()
    return g("user.name"), g("user.email")


# ---------- agent updates ----------

def agent_info():
    """{npm name: {current, mine, bins}}: every account runs the newest installed version of each agent."""
    st = sb.read_json(sb.TOOLS_JSON, {}) or {}
    return {name: dict(ag, mine=ag.get("current")) for name, ag in (st.get("agents") or {}).items()
            if isinstance(ag, dict)}


def all_notices(days=7):
    path = os.path.join(sb.USER_STATE, ME.pw_name, "notices.json")
    try:
        items = sb.read_json(path, []) or []
    except OSError:
        items = []
    return [n for n in items if isinstance(n, dict) and time.time() - n.get("ts", 0) < days * 86400]


def other_notices(days=7):
    """Notices root writes for this user with a "kind", e.g. "request-done" (the owner closed a `box request`)."""
    return [n for n in all_notices(days) if isinstance(n.get("kind"), str) and isinstance(n.get("text"), str)]


def cmd_updates(a):
    print("Coding agents update automatically every night (about 5 AM).")
    info = agent_info()
    if info:
        print(f"\n{'agent':<28}version")
        for name, ag in sorted(info.items()):
            label = f"{', '.join(ag.get('bins') or []) or name}"
            print(f"{label:<28}{ag.get('current') or '-'}")


def cmd_agents(a):
    tv = tools()
    info = agent_info()
    mine = {b: ag.get("mine") for ag in info.values() for b in ag.get("bins") or [] if ag.get("mine")}
    web = {k for k in PORTAL_LOGINS}
    print(f"{'agent':<14}{'version':<12}{'logged in':<11}how to log in")
    for name, label, _, files, envs, how in AGENTS:
        if not shutil.which(name):
            print(f"{label:<14}{'-':<12}{'':<11}not installed (ask the owner: box request \"install {name}\")")
            continue
        ver = mine.get(name) or tv.get(name, {}).get("version", "?")
        print(f"{label:<14}{ver:<12}{'yes' if logged_in(files, envs) else 'NO':<11}"
              + ("on your page (below)" if name in web else how))
    print(f"{'GitHub (gh)':<14}{tv.get('gh', {}).get('version', '-'):<12}{'yes' if gh_ok() else 'NO':<11}"
          "on your page (below)")
    print(f"\nLog in with a click, no terminal needed: {portal_url()}")


def ask(q, default=True):
    try:
        r = input(f"{q} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        return False
    return default if not r else r.startswith("y")


def cmd_setup(a):
    missing = []
    name, email = git_ident()
    if not (name and email):
        missing.append("git identity (git config --global user.name / user.email)")
    if shutil.which("gh") and not gh_ok():
        missing.append("GitHub login (gh auth login --web && gh auth setup-git)")
    if not any(shutil.which(n) and logged_in(f, e) for n, _, _, f, e, _ in AGENTS):
        missing.append("no coding agent is logged in yet (see `box agents`)")
    import sbwhere
    if not (sbwhere.load().get(ME.pw_name) or {}).get("name"):
        missing.append("a display name, so friends' agents find your user by name: ask what people call them, then "
                       f"`box where --name \"{name if name and ' ' in name.strip() else 'Their Name'}\"`")
    if a.check or not sys.stdin.isatty():
        print("setup complete" if not missing else "missing:\n" + "\n".join(f"- {m}" for m in missing))
        return
    print(f"Let's get you set up on {socket.gethostname()}. Ctrl-C any time; rerun with `box setup`.\n")
    # 1. git
    if not (name and email):
        print("1) git identity (used in your commits)")
        name = input(f"   your name{f' [{name}]' if name else ''}: ").strip() or name
        email = input(f"   your email{f' [{email}]' if email else ''}: ").strip() or email
        if name:
            subprocess.run(["git", "config", "--global", "user.name", name])
        if email:
            subprocess.run(["git", "config", "--global", "user.email", email])
    else:
        print(f"1) git identity: {name} <{email}> ✓")
    subprocess.run(["git", "config", "--global", "init.defaultBranch", "main"])
    # 2. github
    if shutil.which("gh"):
        if gh_ok():
            print("2) GitHub: logged in ✓")
        elif ask("2) Log in to GitHub now? (lets you and your agents clone/push private repos)"):
            subprocess.run(["gh", "auth", "login", "--web", "--git-protocol", "https"])
            subprocess.run(["gh", "auth", "setup-git"])
    # 3. agents
    print("\n3) Coding agents. Use your own subscription or API key:")
    avail = [x for x in AGENTS if shutil.which(x[0])]
    for i, (n, label, _, files, envs, _) in enumerate(avail, 1):
        print(f"   {i}. {label:<14} {'logged in ✓' if logged_in(files, envs) else 'not logged in'}")
    try:
        pick = input("   Log in to which? (numbers like 1,3 · Enter to skip): ").strip()
    except EOFError:
        pick = ""
    for tok in pick.replace(" ", ",").split(","):
        if tok.isdigit() and 1 <= int(tok) <= len(avail):
            n, label, cmd, _, _, how = avail[int(tok) - 1]
            print(f"\n--- {label}: {how}")
            subprocess.run(cmd)
    print(f"""
All set. Tips:
  • Start agents inside tmux so they keep running when you disconnect:  tmux new -A -s main
    (detach: Ctrl-b d · come back later: tmux attach)
  • Keep each project as a git repo in your home folder (~/myapp) and push it to GitHub. Projects idle for
    {CFG['PROJECT_TTL_DAYS']} days are archived ({archive_until_text()}), but only once everything is pushed.
  • `box` shows your usage · `box agents` shows agent logins · `box rules` shows what your agents are told
  • `box updates` shows your installed agent versions
""")
    os.makedirs(os.path.join(HOME, ".sharedbox"), exist_ok=True)
    open(os.path.join(HOME, ".sharedbox", "setup-done"), "w").close()


def cmd_welcome(a):
    r = ports()
    tv = tools()
    have = ", ".join(t["label"] for k, t in sorted(tv.items())
                     if k in ("claude", "codex", "gemini", "antigravity", "opencode")) or "see `box agents`"
    print(f"""
Welcome to {BRAND} on {socket.gethostname()}, {ME.pw_name}!

  Agents installed:  {have}
  Your ports:        {f'{r[0]}-{r[1]}' if r else 'any'}
  Your page:         {portal_url()}
                     log in to your agent + GitHub with a click, then "Open T3 in this browser"
  Or terminal:       tmux new -A -s main   →   mkdir ~/myapp && cd ~/myapp && claude
                     (`box setup` does the logins here instead)

Your agents already know the house rules (limits, where files go, how to run builds and servers).
""")


PKG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,99}")  # = sharedbox-admin's (root checks again)
REQ_SENT = os.path.join(HOME, ".sharedbox", "requests-sent.json")
REQ_FINAL = ("installed", "done", "declined")


def my_requests():
    """My requests as root last recorded them, plus ones root hasn't picked up yet (state "sent")."""
    try:
        theirs = (sb.read_json(os.path.join(sb.USER_STATE, ME.pw_name, "requests.json"), {}) or {}).get("requests") or []
    except OSError:
        theirs = []
    known = {r.get("id") for r in theirs}
    sent = [dict(r, state="sent") for r in (sb.read_json(REQ_SENT, []) or [])
            if isinstance(r, dict) and r.get("id") not in known and time.time() - r.get("ts", 0) < 86400]
    return [r for r in theirs if isinstance(r, dict)] + sent


def request_line(r):
    what = ("install " + " ".join(r.get("packages") or []) if r.get("kind") == "install" else r.get("text") or "")
    state = {"sent": "sent, not picked up yet", "new": "received", "queued": "queued", "installing": "installing",
             "approved": "approved by the owner, installing", "reviewing": "the request agent is looking at it",
             "waiting": "waiting for the owner",
             "installed": "installed", "done": "done", "declined": "declined"}.get(r.get("state"), r.get("state"))
    return (f"{fmt_ts(r['ts']) if r.get('ts') else '?'}  [{state}] {sb.printable(what)}"
            + (f"  ({sb.printable(r['reason'])})" if r.get("reason") else ""))


def cmd_request(a):
    words = list(a.text or [])
    if words == ["status"]:
        mine = my_requests()
        if a.json:
            print(json.dumps({"ok": True, "requests": mine}))
            return
        if not mine:
            print("no requests in the last 30 days")
        for r in mine:
            print(request_line(r))
        return
    pkgs = None
    if len(words) >= 2 and words[0] == "install":
        pkgs = [w.strip() for w in words[1:]]
        if not all(PKG_RE.fullmatch(p) for p in pkgs) or len(pkgs) > 20:
            pkgs = None  # "install ffmpeg (system package) for ..." as separate words: free text
    text = " ".join(words).strip()
    if not text:
        sys.exit('usage: box request install PKG [PKG...] [--why "what it is for"]\n'
                 '       box request "anything else, in plain words"\n       box request status')
    if len(text) > 1000 or len(a.why or "") > 300:
        sys.exit("keep it under 1000 characters (--why: 300)")
    rid = f"{ME.pw_name}-{int(time.time())}-{os.getpid()}"
    body = json.dumps({"install": pkgs, "why": a.why or ""}) if pkgs else \
        (text + (f" (why: {a.why})" if a.why else "")) + "\n"
    path = os.path.join(sb.REQUESTS, rid + (".json" if pkgs else ".txt"))
    tmp = os.path.join(sb.REQUESTS, f".{rid}.tmp")
    try:
        # 0600: other friends can't list the directory but could guess names; written to a dotfile first,
        # so root never picks up half a request
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(body)
        os.rename(tmp, path)
    except OSError as e:
        sys.exit(provisioner_trouble(f"couldn't file the request ({e.strerror or e})"))
    sent = [r for r in (sb.read_json(REQ_SENT, []) or []) if isinstance(r, dict)
            and time.time() - r.get("ts", 0) < 86400][-50:]
    sent.append({"id": rid, "ts": int(time.time()), "kind": "install" if pkgs else "text",
                 **({"packages": pkgs} if pkgs else {"text": text})})
    os.makedirs(os.path.dirname(REQ_SENT), exist_ok=True)
    sb.write_json(REQ_SENT, sent, mode=0o600)
    rec = None
    # most requests are settled within a minute (installed, or answered by the request agent): wait for it
    deadline = time.time() + (a.wait if a.wait is not None else 240)
    while time.time() < deadline:
        rec = next((r for r in my_requests() if r.get("id") == rid), None)
        if rec and rec.get("state") in REQ_FINAL + ("waiting",):
            break
        time.sleep(2)
    rec = rec or {"id": rid, "state": "sent"}
    if a.json:
        print(json.dumps({"ok": True, "id": rid, "request": rec}))
        return
    st = rec.get("state")
    if st == "installed":
        print(f"installed: {' '.join(pkgs)}" + (f" ({rec['reason']})" if rec.get("reason") else ""))
    elif st == "done":
        print("done" + (f": {rec['reason']}" if rec.get("reason") else ""))
    elif st == "waiting":
        print(f"waiting for the owner ({rec.get('reason') or 'needs their OK'}). Carry on with other work; your agent "
              "sees the answer in `box status` and `box request status`.")
    elif st == "declined":
        print(("not installed" if rec.get("by") == "auto" else "declined")
              + (f": {rec['reason']}" if rec.get("reason") else ""))
    else:
        print("request received, still being looked at; check `box request status` in a few minutes. "
              "Meanwhile, most tools install into your home folder without asking: "
              "`npm i -g X`, `uv tool install X`, `pipx install X`, `cargo install X`, `go install X`.")



def cmd_install(a):
    """`box install PKG...` = `box request install PKG...`: most packages install within a minute into the asker's
    own Nix profile on this machine, with no sudo and nobody's approval."""
    if not a.packages:
        print("usage: box install PKG [PKG...] [--why \"what it's for\"]\n\n"
              "Installs packages from nixpkgs for you, on this machine (check the name with `nix search nixpkgs WORD`;\n"
              "capitals count), usually within a minute, with no admin rights or approval needed.\n"
              "Already on every machine: build tools and headers,\n"
              "Python/Node/Go/Rust, Tauri/GTK/WebKit, Playwright's libraries, ffmpeg, ImageMagick, LaTeX,\n"
              "LibreOffice, pandoc, tesseract, fonts, database clients (`box help requests`).")
        return
    cmd_request(argparse.Namespace(text=["install", *a.packages], why=a.why, json=a.json, wait=a.wait))


# Lets someone with only a browser start T3 and log in to their agents/GitHub from the join page.
# Every action prints exactly one JSON line on stdout.

PORTAL_LOGINS = {
    # key: (label, command, the user pastes a code back?)
    # a one-year token (`claude setup-token`): it doesn't rotate, so the same one works on every box (copied by
    # federation, read by the claude shim). `claude auth login` tokens rotate and break when copied.
    "claude": ("Claude", ["claude", "setup-token"], True),
    "codex": ("Codex (ChatGPT)", ["codex", "login", "--device-auth"], False),
    "gh": ("GitHub", ["gh", "auth", "login", "--hostname", "github.com", "--git-protocol", "https", "--web"],
           False),
    # links this account's T3 Code to the friend's own T3 account: the T3 app on their laptop then sees this box
    # from anywhere (T3's own relay), no Tailscale or Cloudflare login needed
    "t3connect": ("T3 Connect", ["t3", "connect", "link", "--headless"], False),
    # Google's Antigravity CLI: prints a Google sign-in link (indented, ~700 characters), reads the code the page then
    # shows, saves the token and exits. Never copied to the other boxes (one sign-in per box, like ChatGPT).
    "antigravity": ("Google (Antigravity)", ["antigravity", "acp", "--login"], True),
}
