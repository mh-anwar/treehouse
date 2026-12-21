"""The person's own skills repo on GitHub, on every machine (lib/sbskillsrepo.py)."""

import json
import os
import re
import shutil
import subprocess
import sys
import time

import sbcommon as sb
from sbboxcore import CFG, HOME, fed_peers, fed_remote_json, me_box, user_env
from sbboxagents import gh_ok


def skills_repo_paths():
    import sbskillsrepo as sr
    return (os.path.join(HOME, sr.CONF_REL), os.path.join(HOME, sr.CLONE_REL), os.path.join(HOME, sr.STATE_REL))


def skills_repo_conf():
    conf = sb.read_json(skills_repo_paths()[0], {}) or {}
    return {"repo": str(conf.get("repo") or ""), "ts": int(conf.get("ts") or 0)} if isinstance(conf, dict) else \
        {"repo": "", "ts": 0}


def skills_git(*args, timeout=120):
    env = dict(user_env(), GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="/bin/false")
    return subprocess.run(["git", *args], env=env, capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL)


def skills_repo_sync(force=False, nudged=False):
    """Clone or pull the chosen repo (hourly, or daily while a webhook brings pushes, unless force) and link its
    skills. nudged: a webhook says there's something new (here or on another of this person's machines).
    Returns the state record."""
    import fcntl
    import sbskillsrepo as sr
    conf_p, clone, state_p = skills_repo_paths()
    conf = skills_repo_conf()
    if not conf["repo"]:
        return {"repo": ""}
    st = sb.read_json(state_p, {}) or {}
    now = time.time()
    if not force and st.get("repo") == conf["repo"] and now - int(st.get("ts") or 0) < sr.pull_every(st, now):
        return st
    os.makedirs(os.path.dirname(state_p), exist_ok=True)
    with open(state_p + ".lock", "a") as lock:  # one pull at a time: pushes in a row, the tick, a nudge
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = sb.read_json(state_p, {}) or {}
        return skills_repo_pull(conf, clone, state_p, st, nudged)


def skills_repo_pull(conf, clone, state_p, prev, nudged):
    import sbskillsrepo as sr
    url = f"https://github.com/{conf['repo']}.git"
    err = ""
    try:
        if os.path.isdir(os.path.join(clone, ".git")):
            origin = skills_git("-C", clone, "remote", "get-url", "origin").stdout.strip()
            if origin != url:
                dirty = skills_git("-C", clone, "status", "--porcelain").stdout.strip() or \
                    skills_git("-C", clone, "log", "--oneline", "@{u}..").stdout.strip()
                if dirty:
                    err = (f"the copy of {origin.removeprefix('https://github.com/').removesuffix('.git')} here has "
                           f"changes that aren't on GitHub yet ({clone}); push or remove them first")
                else:
                    sr.unlink_all(HOME, clone)
                    shutil.rmtree(clone)
        if not err and not os.path.isdir(os.path.join(clone, ".git")):
            os.makedirs(os.path.dirname(clone), exist_ok=True)
            r = skills_git("clone", "-q", url, clone, timeout=300)
            if r.returncode:
                err = (f"couldn't copy {conf['repo']} from GitHub" + (
                    ": it's private or doesn't exist, and this machine isn't signed in to GitHub (box login gh)"
                    if not gh_ok() else ": " + (r.stderr.strip().splitlines() or ["no answer"])[-1][:200]))
        elif not err:
            r = skills_git("-C", clone, "pull", "--ff-only", "-q", timeout=120)
            if r.returncode:
                err = "couldn't update it (" + (r.stderr.strip().splitlines() or ["no answer"])[-1][:160] + \
                    "); the skills here stay as they were"
    except (OSError, subprocess.TimeoutExpired) as ex:
        err = f"couldn't update it ({type(ex).__name__})"
    skills = sr.find_skills(clone) if os.path.isdir(clone) else {}
    add, drop, conflicts = sr.plan_links(HOME, clone, skills)
    sr.apply_links(add, drop)
    head = skills_git("-C", clone, "rev-parse", "HEAD", timeout=30) if os.path.isdir(clone) else None
    st = {"repo": conf["repo"], "ts": int(time.time()), "ok": not err, "error": err, "skills": sorted(skills),
          "conflicts": conflicts, "commit": head.stdout.strip() if head and not head.returncode else ""}
    same = prev.get("repo") == conf["repo"]
    for k in ("hook", "nudged"):  # what we know about the webhook outlives a pull
        if same and prev.get(k):
            st[k] = prev[k]
    if nudged:
        st["nudged"] = int(time.time())
    sb.write_json(state_p, st, mode=0o600)
    return st


def skills_repo_secret(make=False):
    """This account's webhook secret (only `box` as this account reads it; root never does), made on first use."""
    import secrets as _secrets
    import sbskillsrepo as sr
    p = os.path.join(HOME, sr.SECRET_REL)
    try:
        with open(p) as f:
            got = f.read().strip()
        if got:
            return got
    except OSError:
        pass
    if not make:
        return ""
    os.makedirs(os.path.dirname(p), mode=0o700, exist_ok=True)
    got = _secrets.token_hex(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(got + "\n")
    return got


def skills_repo_hook_ensure(repo, old=""):
    """Make (or fix) the webhook on GitHub that brings pushes to this machine, with the person's own GitHub
    sign-in; remove ours from `old` (the repo they chose before). Saves and returns {"ok", "url", "why"}.
    No public address or no GitHub sign-in: no hook, and the tick keeps pulling hourly."""
    import sbskillsrepo as sr
    url = sr.hook_url(sb.public_url(CFG)) if sb.public_mode(CFG) == "cloudflare" else ""
    res = {"ok": False, "url": url, "why": "", "ts": int(time.time())}
    if old and old != repo and url and gh_ok():
        r = subprocess.run(["gh", "api", f"repos/{old}/hooks"], env=user_env(), capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        try:
            h = sr.find_hook(json.loads(r.stdout or "[]"), url) if not r.returncode else None
        except ValueError:
            h = None
        if h and h.get("id"):
            subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{old}/hooks/{int(h['id'])}"], env=user_env(),
                           capture_output=True, timeout=60, stdin=subprocess.DEVNULL)
    if not repo:
        return res
    if not url:
        res["why"] = "this machine has no public address; another of your machines may have one"
    elif not gh_ok():
        res["why"] = "this machine isn't signed in to GitHub (box login gh)"
    else:
        r = subprocess.run(["gh", "api", f"repos/{repo}/hooks"], env=user_env(), capture_output=True, text=True,
                           timeout=60, stdin=subprocess.DEVNULL)
        try:
            hooks = json.loads(r.stdout or "[]") if not r.returncode else None
        except ValueError:
            hooks = None
        if hooks is None:
            res["why"] = ("GitHub didn't let this account see the repo's webhooks (it needs admin rights on "
                          f"{repo}): " + (r.stderr.strip().splitlines() or ["no answer"])[-1][:160])
        else:
            h = sr.find_hook(hooks, url)
            body = json.dumps(sr.hook_body(url, skills_repo_secret(make=True)))
            args = ["-X", "PATCH", f"repos/{repo}/hooks/{int(h['id'])}"] if h and h.get("id") else \
                ["-X", "POST", f"repos/{repo}/hooks"]
            r = subprocess.run(["gh", "api", *args, "--input", "-"], env=user_env(), input=body,
                               capture_output=True, text=True, timeout=60)
            res["ok"] = not r.returncode
            prev = (sb.read_json(skills_repo_paths()[2], {}) or {}).get("hook") or {}
            if h and prev.get("url") == url and prev.get("seen"):  # the same hook, fixed: it still delivers
                res["seen"] = prev["seen"]
            if r.returncode:
                res["why"] = "GitHub refused the webhook: " + (r.stderr.strip().splitlines() or ["no answer"])[-1][:160]
    conf_p, clone, state_p = skills_repo_paths()
    st = sb.read_json(state_p, {}) or {}
    if st.get("repo") == repo:
        st["hook"] = res
        sb.write_json(state_p, st, mode=0o600)
    return res


def skills_repo_nudge(peers):
    """A webhook brought a push here: have this person's other machines pull now. {machine: their state}."""
    out = {}
    for peer in peers:
        r = fed_remote_json(peer, "box _portal skills-repo-pull", timeout=400)
        out[peer] = r.get("state") if isinstance(r.get("state"), dict) else {"error": str(r.get("error") or "no answer")}
    return out


def skills_repo_hook_msg():
    """(event, sig, body) of the GitHub message root passed on stdin, if it's for this account's repo and its
    signature checks out with this account's secret; else None."""
    import sbskillsrepo as sr
    try:
        req = json.loads(sys.stdin.read(3 << 20) or "{}")
    except ValueError:
        return None
    if not isinstance(req, dict):
        return None
    event, sig, body = req.get("event"), req.get("sig"), req.get("body")
    repo = skills_repo_conf()["repo"]
    if not (isinstance(body, str) and repo and (sr.hook_repo(body) or "").lower() == repo.lower()):
        return None
    if not sr.signature_ok(skills_repo_secret(), body, sig):
        return None
    return event, sig, body


def skills_repo_wait(since, limit):
    """Block until this machine's copy is at a commit other than `since` (or `limit` seconds pass): the laptop's
    one open connection (share/skills-follow.py). Reads a small local file every 2 s; nothing goes over the network."""
    state_p = skills_repo_paths()[2]
    end = time.time() + max(1, min(limit, 3600))
    while True:
        st = sb.read_json(state_p, {}) or {}
        if st.get("commit") and st["commit"] != since or time.time() >= end:
            return {"ok": True, "repo": st.get("repo") or skills_repo_conf()["repo"], "commit": st.get("commit") or "",
                    "skills": st.get("skills") or []}
        time.sleep(2)


def skills_repo_guess():
    """github.com/LOGIN/skills (LOGIN: this account's GitHub sign-in) when it has skills, else "". Asks GitHub
    about once a day."""
    import sbskillsrepo as sr
    auto_p = os.path.join(HOME, sr.AUTO_REL)
    if not gh_ok() or time.time() - int((sb.read_json(auto_p, {}) or {}).get("ts") or 0) < sr.AUTO_EVERY:
        return ""
    os.makedirs(os.path.dirname(auto_p), exist_ok=True)
    sb.write_json(auto_p, {"ts": int(time.time())}, mode=0o600)

    def gh(*args):
        r = subprocess.run(["gh", "api", *args], env=user_env(), capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
        return r.stdout.strip() if not r.returncode else ""
    login = gh("user", "--jq", ".login")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}", login):
        return ""
    paths = gh(f"repos/{login}/skills/git/trees/HEAD?recursive=1", "--jq", ".tree[].path")
    return f"{login}/skills" if sr.has_skills(paths.splitlines()) else ""


def skills_repo_set(repo, ts=None):
    """Choose the repo here ("" = off), sync now and make its webhook. Returns the state record."""
    import sbskillsrepo as sr
    conf_p, clone, state_p = skills_repo_paths()
    old = skills_repo_conf()["repo"]
    os.makedirs(os.path.dirname(conf_p), mode=0o700, exist_ok=True)
    sb.write_json(conf_p, {"repo": repo, "ts": int(ts or time.time())}, mode=0o600)
    if not repo:
        n = sr.unlink_all(HOME, clone)
        try:
            os.unlink(state_p)
        except FileNotFoundError:
            pass
        try:
            skills_repo_hook_ensure("", old)
        except (OSError, subprocess.SubprocessError):
            pass
        return {"repo": "", "removed": n}
    st = skills_repo_sync(force=True)
    try:
        st = dict(st, hook=skills_repo_hook_ensure(repo, old))
    except (OSError, subprocess.SubprocessError) as ex:
        st = dict(st, hook={"ok": False, "why": f"couldn't make the webhook ({type(ex).__name__})"})
    return st


def skills_repo_push(peers):
    """Copy the choice to the other machines whose choice is older; {machine: their state or error}.
    changed=True where it was copied just now."""
    conf = skills_repo_conf()
    out = {}
    for peer in peers:
        info = fed_remote_json(peer, "box _portal skills-repo-info", timeout=60)
        if not info.get("ok"):
            out[peer] = {"error": "needs a treehouse update" if info.get("error") == "unknown action" else
                         str(info.get("error") or "no answer")}
            continue
        if int(info.get("ts") or 0) >= conf["ts"]:
            out[peer] = info.get("state") if isinstance(info.get("state"), dict) else {}
            continue
        r = fed_remote_json(peer, "box _portal skills-repo-put", json.dumps(conf), timeout=400)
        out[peer] = dict(r["state"], changed=not r.get("kept")) if isinstance(r.get("state"), dict) else \
            {"error": str(r.get("error") or "no answer")}
    return out


def skills_repo_text(st, where="here"):
    if not st.get("repo"):
        return f"{where}: " + (st["error"] if st.get("error") else "off")
    if st.get("error"):
        line = f"{where}: {st['error']}"
    else:
        line = f"{where}: {len(st.get('skills') or [])} skills ({', '.join(st.get('skills') or []) or 'none found'})"
    if st.get("conflicts"):
        line += "; left alone because you have your own with that name: " + ", ".join(st["conflicts"])
    hook = st.get("hook") or {}
    if hook.get("ok") and hook.get("seen"):
        line += "; pushes arrive right away (GitHub webhook)"
    elif hook.get("ok"):
        line += "; GitHub webhook made, waiting for its first message (until then, pulled every hour)"
    elif time.time() - int(st.get("nudged") or 0) < 8 * 86400:
        line += "; pushes arrive right away (through another of your machines)"
    elif hook.get("why"):
        line += f"; no webhook here ({hook['why']})"
    return line


def cmd_skills_repo(a):
    """box skills repo [OWNER/NAME | off | sync] [--here]"""
    import sbskillsrepo as sr
    arg = (a.name or "").strip()
    if arg == "wait":  # the laptop's open connection (share/skills-follow.py)
        print(json.dumps(skills_repo_wait(a.since or "", a.timeout or sr.WAIT_MAX)), flush=True)
        return
    if arg == "follower":  # the laptop's follower script, for an agent there to install
        with open(os.path.join(sb.SHARE_DIR, "skills-follow.py")) as f:
            sys.stdout.write(f.read())
        return
    if not arg or arg == "sync":
        st = skills_repo_sync(force=arg == "sync") if skills_repo_conf()["repo"] else {"repo": ""}
        if arg == "sync" and st.get("repo") and not (st.get("hook") or {}).get("ok"):
            st = dict(st, hook=skills_repo_hook_ensure(st["repo"]))
        if a.json:
            print(json.dumps(dict(st, ok=not st.get("error"))))
            return
        if not st.get("repo"):
            print("No skills repo yet. Set one: box skills repo OWNER/NAME (e.g. your GitHub name/skills)")
            return
        print(f"Skills from github.com/{st['repo']}, linked for Claude Code, Codex and opencode in every project.")
        print("  " + skills_repo_text(st))
        return
    repo = "" if arg == "off" else sr.parse_repo(arg)
    if repo is None:
        sys.exit(f"box skills repo: {arg!r} isn't a GitHub repo (OWNER/NAME, github.com/OWNER/NAME, or off)")
    st = skills_repo_set(repo)
    others = {} if a.here else skills_repo_push(sorted(fed_peers()))
    res = {"ok": not st.get("error"), "repo": repo, "here": st, "machines": others}
    if a.json:
        print(json.dumps(res))
    else:
        print(("Skills repo off; its skills were removed (your own skills stay)." if not repo else
               f"Skills from github.com/{repo}, linked for Claude Code, Codex and opencode in every project; "
               "updated when you push (or about every hour without a webhook). New agent sessions pick them up."))
        print("  " + skills_repo_text(st, me_box()))
        for m, r in others.items():
            print("  " + skills_repo_text(r, m))
    if not res["ok"]:
        sys.exit(1)
