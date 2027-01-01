"""Workspaces: a new agent starts on another machine together with its project's database, app and browser.

lib/sbplace.py keeps work that needs a local service on this machine. This lifts that, only for a machine that has
proved it can run the project (WORKSPACES=1 in sharedbox.conf; off by default):

  box workspace                          machines that are ready, workspaces here, work saved from other machines
  box workspace prepare NAME             rehearse this project on machine NAME now
  box workspace env                      in a workspace: waits for its database, prints the shell variables for it
  box workspace claim KEY [N]            a number nobody else has, on any machine (a migration, say)
  box workspace save | restore ID        save this workspace now | open saved work in a new checkout here
  box _workspace-prepare                 the machine with most room rehearses the project on stdin (background)
  box _workspace-rehearse                that machine's side
  box _workspace-go NAME                 a start was moved to NAME: get its workspace ready (background)
  box _workspace-arrive                  that machine's side
  box _workspace-volume                  a Docker volume of this machine, streamed to the one that asks
  box _workspace-tick                    every minute while there are workspaces here: save them, clean up

What a project needs (`load`): .treehouse/workspace.toml in the project, or ~/.sharedbox/workspaces/recipes/NAME.toml
while it isn't there. A project that needs no local service needs no file: it moves without any of this.
  up, env, down        commands that start the services, print `export` lines for them, and remove them
  slots, busy          how many can run side by side ($SLOT = 1..slots in every command) and a command that succeeds when
                       $SLOT is taken by something else. Without $SLOT in `up`: one at a time
  setup, install       packages for one checkout; things a machine needs once (tools, a browser)
  check                proves in a rehearsal that the app works (a browser test); env's variables are set
  base                 branch the checkouts build on, kept as it is at home, pushed or not
  carry                Docker volumes brought from home: [{volume, image, info, lock}]; info: a file that says which
                       version it is, lock: a file whose flock keeps it still while it's read
  secrets              names that get made-up values in .env.local; the real ones never travel
  absent               paths that must not exist on the other machine (a key to production)
  locked, locked_why   folders made read-only there, so a script that hands out numbers can't do it silently
  claim                {KEY: command that prints the next free number}
  memory_gb            what one agent needs with everything running
  stay                 words in a task that keep it at home
  idle                 a command that stops services nobody uses

Rules:
- Rehearse first: a machine is ready only after a complete start there worked (checkout, packages, services, check,
  stop). In the background, at low priority, one at a time, only on a calm machine with room, never at home. A start never
  waits for it: it runs at home, and a later one can move.
- The agent starts at once, its services beside it; `box workspace env` waits for them.
- Nothing is stranded: while a workspace lives, its commits and uncommitted files are saved every minute as a ref in
  home's repository (refs/treehouse/away/MACHINE/ID), by SSH between the linked machines, never to the project's
  origin. The agent's index and files aren't touched. Services go away only after the last save arrived.
- Nothing at home is overwritten: a ref that isn't what this machine last wrote is kept and a new name used.
- A claimed number is a ref in the origin, made only if it doesn't exist: the origin decides who was first, so no
  machine of ours has to be on. Without the origin there is no number, never a possible duplicate.

Stdlib only. Commands and other machines go through run()/far(), which the tests replace.
"""

import contextlib
import fcntl
import fnmatch
import glob
import grp
import hashlib
import json
import os
import pwd
import re
import secrets as pysecrets
import shlex
import shutil
import subprocess
import sys
import threading
import time

import sbbalance
import sbprojects

DIR_REL = os.path.join(".sharedbox", "workspaces")
FILE = os.path.join(".treehouse", "workspace.toml")
BOX = os.environ.get("TREEHOUSE_BOX") or "/usr/local/bin/box"
AWAY, CLAIMS = "refs/treehouse/away", "refs/treehouse/claims"
READY_FOR = 7 * 86400        # a rehearsal older than this no longer says enough
REFRESH_EVERY = 86400        # lockfile, migrations or the project's scripts changed: rehearsed again, at most daily
ARRIVE_WAIT = 180            # how long the other machine waits for T3 to make the checkout
FRESH_WAIT = 15              # and how long a start waits for a newer version of a carried volume
CLAIM_WAIT = 60              # how long `env` waits for the start of a checkout that nothing has claimed yet
ARRIVE_EARLY = 10            # and T3 may have made it this long before the other machine heard of it
SAVE_EVERY = 60
SLEEP_AFTER = 12 * 3600      # nothing changed for this long: its services are removed (`env` starts them again)
KEEP_MERGED, KEEP_SAVED = 7 * 86400, 30 * 86400
MAX_FILE = 50 << 20          # a new file over this isn't saved, and named
FREE_GB = 20                 # disk a rehearsal needs free
NICE = ("nice", "-n", "15", "ionice", "-c", "3")
TEXT = ("base", "up", "env", "down", "setup", "check", "busy", "idle", "locked_why")
LISTS = ("install", "secrets", "absent", "locked", "stay")
REBUILT = ("node_modules", ".venv", "venv", "target", "vendor", ".next", ".turbo", "dist", "build", "__pycache__", ".cache")


class Trouble(Exception):
    """Said to the agent or the log as it is."""


# ---------- what a project needs ----------

def base_dir(home):
    return os.path.join(home, DIR_REL)


def load(root, home):
    """The project's needs as a dict, None without a file. A file that is wrong raises Trouble."""
    import tomllib
    name = os.path.basename(root.rstrip("/"))
    for path in (os.path.join(root, FILE), os.path.join(base_dir(home), "recipes", name + ".toml")):
        try:
            with open(path, "rb") as f:
                return check_recipe(tomllib.load(f), path)
        except FileNotFoundError:
            continue
        except (OSError, tomllib.TOMLDecodeError) as ex:
            raise Trouble(f"{path}: {ex}") from ex
    return None


def check_recipe(r, path="workspace.toml"):
    known = {*TEXT, *LISTS, "slots", "memory_gb", "carry", "claim"}
    bad = [k for k in r if k not in known]
    bad += [k for k in TEXT if k in r and not isinstance(r[k], str)]
    bad += [k for k in LISTS if k in r and not (isinstance(r[k], list) and all(isinstance(x, str) for x in r[k]))]
    bad += [k for k in ("slots", "memory_gb") if k in r and (isinstance(r[k], bool) or not isinstance(r[k], (int, float)))]
    if not isinstance(r.get("claim", {}), dict) or not isinstance(r.get("carry", []), list) \
            or any(not isinstance(c, dict) or not c.get("volume") or not c.get("image") for c in r.get("carry", [])):
        bad.append("carry or claim")
    if not all(r.get(k) for k in ("up", "env", "down")):
        bad.append("up, env and down are all needed")
    if bad:
        raise Trouble(f"{path}: not understood: {', '.join(bad)}")
    r["slots"] = max(1, int(r.get("slots") or 1)) if "$SLOT" in r["up"] else 1
    r.setdefault("memory_gb", 2.0)
    return r


def digest(*parts):
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:16]


def recipe_id(recipe):
    """Changes with the project's file and with this code: either one makes an earlier rehearsal worthless."""
    with open(os.path.abspath(__file__), encoding="utf-8") as f:
        return digest(json.dumps(recipe, sort_keys=True), f.read())


def contents_id(root, recipe, ref="HEAD", git=sbprojects.run_git):
    """Changes with what the project's commands read: lockfiles, migrations, and the scripts the file names."""
    import sbmulti
    words = {w for k in TEXT if k in recipe for w in re.findall(r"[\w./-]+/[\w.-]+", recipe[k])}
    paths = [p for p in sorted({*sbmulti.LOCKFILES, "supabase/migrations", "supabase/config.toml", *words})
             if not p.startswith("/")]
    return digest(git(["ls-tree", ref, "--", *paths], cwd=root)[1])


def fits(data, need, starts=0):
    """This machine's free memory takes one more agent with everything running, after `starts` that are on their way."""
    avail, total = data.get("mem_avail_b"), data.get("mem_total_b")
    if not isinstance(avail, (int, float)) or not isinstance(total, (int, float)):
        return False
    gb = 1 << 30
    return avail / gb - max(2.0, total / gb * 0.1) - starts * need >= need


def stay_word(recipe, text):
    """The word of the project's `stay` list that the task uses, or "". A guess: note() covers what it misses."""
    return next((s for s in recipe.get("stay") or [] if re.search(rf"(?<![\w-]){re.escape(s)}(?![\w-])", text, re.I)), "")


def note(recipe, home_name, home_root, there):
    """What a moved agent is told about its workspace."""
    s = (f"\n\nThis project's services (its own test database, and the variables the app and browser tests need) are "
         f"starting for you now. Work on; in each shell that needs them run `eval \"$(box workspace env)\"`, which waits "
         f"until they're ready. Where the project's notes say {home_root}, use {there} here. ")
    if recipe.get("locked"):
        s += (recipe.get("locked_why") or "Numbers are not handed out here.") + " "
    for k in recipe.get("claim") or {}:
        s += f"For a new {k} number run `box workspace claim {k}`. "
    return s + (f"Your work is saved to {home_name} every minute, uncommitted files too, except what Git ignores. Production, "
                f"merging and files kept only in the main checkout work only on {home_name}: there are no keys for them "
                f"here on purpose. If the task needs one of them, don't look for keys; stop and answer \"this only works "
                f"on {home_name}\".")


# ---------- commands ----------

def user_env(home, **more):
    env = {**os.environ, "HOME": home, "TREEHOUSE_DOCKER_EXPRESS": "1", "CI": "1",
           "PATH": f"{home}/.local/bin:/usr/local/bin:" + os.environ.get("PATH", "/run/current-system/sw/bin:/usr/bin:/bin"),
           **more}
    sock = f"/run/user/{os.getuid()}/docker.sock"     # an account with its own Docker; a shell over SSH doesn't know
    if "DOCKER_HOST" not in env and os.path.exists(sock) and not os.access("/var/run/docker.sock", os.W_OK):
        env["DOCKER_HOST"] = "unix://" + sock
    return env


def run(cmd, cwd=None, env=None, timeout=600, stdin=None, log=None, nice=False):
    """(exit code, output) of a shell command, 124 on timeout. log: a file its output is added to."""
    argv = [*(NICE if nice else ()), "bash", "-c", cmd]
    p = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT if log else subprocess.PIPE, text=True,
                         errors="replace", start_new_session=True)
    try:
        out, err = p.communicate(stdin, timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        os.killpg(p.pid, 15)
        out, err = p.communicate()
        rc = 124
    if log:
        with open(log, "a") as f:
            f.write(f"$ {cmd}\n{out}[exit {rc}]\n")
    return rc, out if rc == 0 or log else (out or "") + (err or "")


def far(dest, cmd, stdin=None, timeout=60):
    """(exit code, output) on another machine; dest "" is this one (tests)."""
    import sbmulti
    if not dest:
        return run(cmd, cwd=os.path.expanduser("~"), stdin=stdin, timeout=timeout, env=user_env(os.path.expanduser("~")))
    return run(shlex.join(["ssh", *sbmulti.SSH_OPTS, dest, cmd]), stdin=stdin, timeout=timeout)


def url(dest, path):
    return f"{dest}:{path}" if dest else os.path.join(os.path.expanduser("~"), path)


def must(rc_out, what):
    rc, out = rc_out
    if rc != 0:
        raise Trouble(f"{what}: {sbprojects.last_line(out)}")
    return out


def git(args, cwd, env=None, timeout=120, what=""):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, errors="replace", timeout=timeout,
                       stdin=subprocess.DEVNULL, env={**os.environ, **sbprojects.GIT_ENV, **(env or {})})
    if r.returncode != 0:
        raise Trouble(f"{what or 'git ' + args[0]}: {sbprojects.last_line(r.stderr or r.stdout)}")
    return r.stdout.strip()


@contextlib.contextmanager
def locked(path, wait=True, why=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError as ex:
            raise Trouble(why or "something else is using it") from ex
        yield


def ready_store(home):
    return sbbalance.locked_store(os.path.join(base_dir(home), "ready.json"))


def ready_info(home, now=None):
    """{project: {"recipe", "contents", "ts"}} of the rehearsals here that still count: other machines ask (_route-info)."""
    now = time.time() if now is None else now
    d = sbprojects.read_json(os.path.join(base_dir(home), "ready.json"), {})
    return {k: {x: v[x] for x in ("recipe", "contents", "ts")} for k, v in d.items() if isinstance(v, dict) and 0 <= now - v.get("ts", 0) < READY_FOR}


# ---------- a rehearsal (on the machine that may get agents) ----------

def docker_readers(me, groups=None, primary=None):
    """Other accounts that can read every Docker volume here (the docker group is as good as root)."""
    try:
        g = grp.getgrnam("docker") if groups is None else groups
    except KeyError:
        return []
    who = {*g.gr_mem, *(u.pw_name for u in (pwd.getpwall() if primary is None else primary) if u.pw_gid == g.gr_gid)}
    return sorted(who - {me, "root"})


def calm(home, recipe, data):
    """Why this machine shouldn't rehearse now, or ""."""
    if data.get("level") not in (None, "calm") or (data.get("load5") or 0) > 0.5 * (data.get("ncpu") or 1):
        return "it's busy"
    if not fits(data, recipe["memory_gb"]):
        return "it hasn't enough free memory"
    if shutil.disk_usage(home).free < FREE_GB << 30:
        return f"it has under {FREE_GB} GB of disk free"
    return ""


def ensure_copy(home, req):
    """~/NAME there: the project, with home's own base branch (pushed or not) and the same origin. Anything else in that
    folder is left alone."""
    path, src = os.path.join(home, req["name"]), url(req["dest"], req["root"])
    if not os.path.lexists(path):
        tmp = path + ".treehouse-new"
        shutil.rmtree(tmp, ignore_errors=True)
        git(["init", "-q", tmp], cwd=home)
        git(["remote", "add", "origin", req["url"]], cwd=tmp)
        git(["fetch", "-q", src, f"+refs/heads/{req['base']}:refs/remotes/home/{req['base']}"], cwd=tmp, timeout=1800,
            what="copying the project")
        git(["switch", "-q", "--no-track", "-c", req["base"], f"refs/remotes/home/{req['base']}"], cwd=tmp)
        os.rename(tmp, path)
    elif sbprojects.norm_url(git(["config", "--get", "remote.origin.url"], cwd=path)) not in (
            sbprojects.norm_url(req["url"]), sbprojects.norm_url(src)):
        raise Trouble(f"~/{req['name']} there is a different repo; left alone.")
    refresh_base(path, req, src)
    sbprojects.run_git(["fetch", "-q", "origin"], cwd=path, timeout=300)       # T3 fetches again when it starts one
    sbprojects.run_git(["remote", "set-head", "origin", "-a"], cwd=path)
    return path


def refresh_base(path, req, src):
    """Its base branch as it is at home. Only ever forward, never over work that is there. One at a time: Git refuses a
    second fetch in the same repository."""
    with locked(os.path.join(path, ".git", "treehouse-base.lock")):
        fetch_base(path, req, src)


def fetch_base(path, req, src):
    ref = f"refs/remotes/home/{req['base']}"
    git(["fetch", "-q", src, f"+refs/heads/{req['base']}:{ref}"], cwd=path, timeout=600, what="fetching from home")
    if sbprojects.run_git(["rev-parse", "-q", "--verify", "refs/heads/" + req["base"]], cwd=path)[0] != 0:
        git(["branch", "--no-track", req["base"], ref], cwd=path)
    elif sbprojects.run_git(["merge-base", "--is-ancestor", ref, req["base"]], cwd=path)[0] == 0:
        return
    elif git(["branch", "--show-current"], cwd=path) == req["base"]:
        git(["merge", "-q", "--ff-only", ref], cwd=path, what=f"{req['base']} there has work of its own")
    else:
        git(["fetch", "-q", ".", f"{ref}:refs/heads/{req['base']}"], cwd=path, what=f"{req['base']} there has work of its own")


SUM = ("cd /v && [ ! -e postmaster.pid ] && find . -type f -print0 | sort -z | xargs -0 -r sha256sum | sha256sum | cut -c1-64")


def reader(volume, image, cmd, ro=True, flags=""):
    """A docker command that sees one volume and nothing else: no network, no other files."""
    return (f"docker run --rm {flags} --network none --entrypoint sh -v {shlex.quote(volume)}:/v{':ro' if ro else ''} "
            f"{shlex.quote(image)} -c {shlex.quote(cmd)}")


def send_volume(home, req, out):
    """This machine's side of a carried volume: its version (a JSON line), then the data. The project's own lock is held
    meanwhile, so it can't be rebuilt under the copy."""
    c, env = req["carry"], user_env(home)
    with locked(os.path.join(req["root"], c["lock"])) if c.get("lock") else contextlib.nullcontext():
        info = read_text(os.path.join(req["root"], c["info"])) if c.get("info") else ""
        head = {"info": info}
        if info != req.get("have") or not info:
            head["sum"] = must(run(reader(c["volume"], c["image"], SUM), env=env), f"reading {c['volume']}").strip()
            if len(head["sum"]) != 64:
                raise Trouble(f"{c['volume']} is in use")
        out.write(json.dumps(head).encode() + b"\n")
        out.flush()
        if "sum" in head:
            cmd = reader(c["volume"], c["image"], "cd /v && tar --numeric-owner -cf - .")
            subprocess.run([*NICE, "bash", "-c", f"set -o pipefail; {cmd} | zstd -q -3"], env=env, stdout=out, check=True)


def read_text(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return ""


def carry_volume(home, req, main, c, me, ask=None, gate=None):
    """Bring one volume from home when home's is another version. Straight from Docker to Docker over SSH, never a file
    in between, compared by checksum, and swapped in only when complete and `gate` is free. Returns whether it changed."""
    import sbmulti
    others = docker_readers(me)
    if others:
        raise Trouble(f"{', '.join(others)} can read Docker's data here, so {c['volume']} isn't copied")
    env, new = user_env(home), c["volume"] + "-incoming"
    have = read_text(os.path.join(main, c["info"])) if c.get("info") and run(
        f"docker volume inspect {shlex.quote(c['volume'])}", env=env)[0] == 0 else ""
    must(run(f"docker image inspect {shlex.quote(c['image'])} >/dev/null 2>&1 || docker pull -q {shlex.quote(c['image'])}",
             env=env, timeout=1800, nice=True), "downloading the database program")
    ask = ask or ["ssh", *sbmulti.SSH_OPTS, req["dest"], BOX + " _workspace-volume"]
    p = subprocess.Popen(ask, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    p.stdin.write(json.dumps({"root": req["root"], "carry": c, "have": have}).encode())
    p.stdin.close()
    try:
        head = json.loads(first_line(p.stdout) or "{}")
        if "sum" not in head:
            if head.get("info") and head["info"] == have:
                return False
            raise Trouble(f"home didn't send {c['volume']}: " + sbprojects.last_line(p.stderr.read().decode(errors="replace")))
        run(f"docker volume rm -f {new}; docker volume create {new}", env=env)
        w = subprocess.run(["bash", "-c", "set -o pipefail; zstd -dq | " + reader(
            new, c["image"], "cd /v && tar --numeric-owner -xpf -", ro=False, flags="-i")], stdin=p.stdout, env=env,
            capture_output=True, timeout=1800)
        if w.returncode != 0 or p.wait(60) != 0 or run(reader(new, c["image"], SUM), env=env)[1].strip() != head["sum"]:
            raise Trouble(f"the copy of {c['volume']} isn't complete; not used")
        with gate or contextlib.nullcontext(), locked(os.path.join(main, c["lock"])) if c.get("lock") else contextlib.nullcontext():
            v = shlex.quote(c["volume"])
            must(run(f"docker volume rm -f {v} >/dev/null; docker volume create {v} >/dev/null && docker run --rm --network none "
                     f"--entrypoint sh -v {new}:/from:ro -v {v}:/to {shlex.quote(c['image'])} -c 'cp -a /from/. /to/'",
                     env=env), f"putting {c['volume']} in place")
            if c.get("info"):
                os.makedirs(os.path.dirname(os.path.join(main, c["info"])), exist_ok=True)
                with open(os.path.join(main, c["info"]), "w") as f:
                    f.write(head["info"])
        return True
    finally:
        p.kill()
        p.wait()
        p.stdout.close()
        p.stderr.close()
        run(f"docker volume rm -f {new}", env=env)


def first_line(f):
    """One line, without reading ahead into the data behind it."""
    out = b""
    while len(out) < 65536 and (c := os.read(f.fileno(), 1)) and c != b"\n":
        out += c
    return out.decode(errors="replace")


def make_secrets(main, names):
    """The names the app wants in .env.local, with values made up here. A file that is there is only added to."""
    path = os.path.join(main, ".env.local")
    have = {ln.split("=", 1)[0].strip() for ln in read_text(path).splitlines()}
    add = [n for n in names if n not in have]
    if add:
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600), "a") as f:
            f.writelines(f"{n}={pysecrets.token_hex(32)}\n" for n in add)


def lock_dirs(main, recipe):
    for d in recipe.get("locked") or []:
        p = os.path.join(main, d)
        os.makedirs(p, exist_ok=True)
        os.chmod(p, 0o555)


def in_slot(cmd, home, slot, cwd, log=None, timeout=900, env_cmd="", nice=False):
    """One of the project's commands, with $SLOT; env_cmd: the services' variables first."""
    if env_cmd:
        cmd = f'eval "$({env_cmd})" || exit 90\n{cmd}'
    return run(cmd, cwd=cwd, env=user_env(home, SLOT=str(slot)), log=log, timeout=timeout, nice=nice)


def free_slot(home, key, recipe, main):
    """A slot no workspace here has and nothing else uses, or 0. Call it under the project's lock."""
    taken = {r["slot"] for r in live(home) if r["key"] == key and r["state"] != "asleep"}
    for n in range(1, recipe["slots"] + 1):
        if n not in taken and not (recipe.get("busy") and in_slot(recipe["busy"], home, n, main, timeout=30)[0] == 0):
            return n
    return 0


def rehearse(home, req, me, data, t3_add, say=print):
    """Everything a start needs, and one complete start, on this machine. Returns the entry for ready.json; Trouble says
    why it isn't ready. Cleans up its checkout and services either way; downloads and packages stay for next time."""
    recipe, key = check_recipe(dict(req["recipe"])), req["key"]
    d = base_dir(home)
    log = os.path.join(d, "logs", f"rehearsal-{req['name']}.log")
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with locked(os.path.join(d, "rehearsal.lock"), wait=False, why="another rehearsal is running there"):
        why = calm(home, recipe, data())
        if why:
            raise Trouble(why)
        found = [p for p in recipe.get("absent") or [] if os.path.exists(os.path.expanduser(p.replace("~", home, 1)))]
        if found:
            raise Trouble(f"it has {', '.join(found)}, which must stay at home")
        t0 = time.monotonic()
        open(log, "w").close()
        main = ensure_copy(home, req)
        say(f"project copied ({time.monotonic() - t0:.0f} s)")
        for c in recipe.get("carry") or []:
            t = time.monotonic()
            say(f"{c['volume']}: {'copied' if carry_volume(home, req, main, c, me) else 'already here'} ({time.monotonic() - t:.0f} s)")
        make_secrets(main, recipe.get("secrets") or [])
        for cmd in recipe.get("install") or []:
            t = time.monotonic()
            must(run(cmd, cwd=main, env=user_env(home), log=log, timeout=1800, nice=True), f"`{cmd[:60]}` failed")
            say(f"`{cmd[:60]}` ({time.monotonic() - t:.0f} s)")
        lock_dirs(main, recipe)
        tree, times = os.path.join(d, "rehearsal", req["name"]), {}
        with locked(os.path.join(d, req["name"] + ".lock")):
            remove_tree(main, tree)
            slot = free_slot(home, key, recipe, main)
        if not slot:
            raise Trouble("no free slot there")
        try:
            git(["worktree", "add", "-q", "--detach", tree, req["base"]], cwd=main)
            for what in ("setup", "up", "check"):
                if recipe.get(what):
                    t = time.monotonic()
                    must(in_slot(recipe[what], home, slot, tree, log, env_cmd=recipe["env"] if what == "check" else "",
                                 nice=True), f"{what} failed there ({log})")
                    times[what] = round(time.monotonic() - t, 1)
                    say(f"{what}: {times[what]:.0f} s")
        finally:
            in_slot(recipe["down"], home, slot, tree if os.path.isdir(tree) else main, log, timeout=300)
            remove_tree(main, tree)
        ok, why = t3_add(main, req["name"])
        if not ok:
            raise Trouble("not added to T3: " + why)
        entry = {"ts": time.time(), "recipe": recipe_id(check_recipe(dict(req["recipe"]))), "contents": contents_id(main, recipe, req["base"]),
                 "root": main, "times": times, "seconds": round(time.monotonic() - t0)}
        ready_store(home)(lambda s: s.__setitem__(key, entry))
        return entry


def remove_tree(main, tree):
    sbprojects.run_git(["worktree", "remove", "--force", tree], cwd=main)
    shutil.rmtree(tree, ignore_errors=True)
    sbprojects.run_git(["worktree", "prune"], cwd=main)


# ---------- a start arrives ----------

def live(home):
    """The workspaces on this machine: one JSON file each, so a crash can't lose another's."""
    d = os.path.join(base_dir(home), "live")
    try:
        names = sorted(n for n in os.listdir(d) if n.endswith(".json"))
    except OSError:
        return []
    rows = [r for n in names if (r := sbprojects.read_json(os.path.join(d, n), {})).get("id")]
    # a start that a restart of the machine cut off: nothing runs, so `env` starts its services again like stopped ones
    return [{**r, "state": "ready"} if r["state"] == "starting" and r.get("boot") != sbbalance.boot_id() else r for r in rows]


def put(home, rec):
    sbprojects.write_json(os.path.join(base_dir(home), "live", rec["id"] + ".json"), rec)


def forget(home, rec):
    with contextlib.suppress(OSError):
        os.remove(os.path.join(base_dir(home), "live", rec["id"] + ".json"))


def new_checkout(home, main, since):
    """The checkout T3 just made of this project that no start has taken yet: (path, id), or None."""
    d = os.path.join(main, ".git", "worktrees")
    taken = {r["worktree"] for r in live(home)}
    try:
        rows = sorted((os.stat(os.path.join(d, n)).st_ctime, n) for n in os.listdir(d))
    except OSError:
        return None
    for ts, n in rows:
        path = os.path.dirname(read_text(os.path.join(d, n, "gitdir")).strip())
        # a folder's time also moves when Git works in it: only one whose .git was made since then is new
        dot = os.path.join(path, ".git")
        if ts >= since and path and path not in taken and os.path.exists(dot) and os.stat(dot).st_mtime >= since:
            return path, re.sub(r"[^\w.-]", "-", n)[-60:]
    return None


def arrive(home, req, me, wait=ARRIVE_WAIT, timer=None):
    """This machine's side of a moved start: bring the base up to date while T3 makes the checkout, then its packages and
    services. Returns the workspace, or None when no checkout came."""
    recipe = check_recipe(dict(req["recipe"]))
    main, since, d = os.path.join(home, req["name"]), time.time() - req.get("age", 0) - ARRIVE_EARLY, base_dir(home)
    late, me_in = [], pysecrets.token_hex(4)

    def coming(s):
        """The commits of starts that are on their way or just came: nothing says which checkout is whose."""
        for k in [k for k, (ts, _) in s.items() if time.time() - ts > wait]:
            del s[k]
        s[me_in] = [time.time(), req.get("sha") or ""]
        return {sha for _, sha in s.values()}
    arriving = sbbalance.locked_store(os.path.join(d, "arriving.json"))
    arriving(coming)

    gate, code = threading.Lock(), threading.Event()     # gate: held while services start from the carried volumes

    def fresh():
        try:
            refresh_base(main, req, url(req["dest"], req["root"]))
            code.set()
            for c in recipe.get("carry") or []:
                carry_volume(home, req, main, c, me, gate=gate)
        except (Trouble, OSError, subprocess.SubprocessError) as ex:
            late.append(str(ex))       # what's here will do
        finally:
            code.set()
    t = threading.Thread(target=fresh, daemon=True)
    t.start()
    end, found = time.monotonic() + wait, None
    while not found and time.monotonic() < end:
        with locked(os.path.join(d, req["name"] + ".lock")):
            found = new_checkout(home, main, since)
            if found:
                t0 = time.time()
                path, wid = found
                slot = free_slot(home, req["key"], recipe, main)
                rec = {"id": wid, "key": req["key"], "name": req["name"], "worktree": path, "main": main, "slot": slot,
                       "recipe": recipe, "dest": req["dest"], "root": req["root"], "home": req["home"], "others": req["others"],
                       "machine": req["to"], "since": t0, "boot": sbbalance.boot_id(), "state": "starting", "log": os.path.join(d, "logs", wid + ".log")}
                put(home, rec)
        if not found:
            time.sleep(0.3)
    if not found:
        return None
    if timer:
        timer()
    # the same check and command the agent was given; whoever comes first does it. Not when starts at another commit
    # arrive at the same time: this checkout may be theirs
    if req.get("sha") and arriving(lambda s: {sha for _, sha in s.values()}) == {req["sha"]}:
        pin(path, req)
    code.wait(60)
    t.join(max(0, FRESH_WAIT - (time.time() - t0)))
    with gate:       # a newer volume that isn't here yet is for the next start
        rec = start(home, {**rec, "old_base": late[0] if late else "a newer one was still on its way" if t.is_alive() else ""})
    t.join(600)
    return rec


def pin(path, req):
    def at():
        return sbprojects.run_git(["rev-parse", "HEAD"], cwd=path)[1].strip()
    if at() != req["sha"] and not sbprojects.run_git(["status", "--porcelain"], cwd=path)[1].strip():
        sbprojects.run_git(["fetch", "-q", url(req["dest"], req["tree"]), req["sha"]], cwd=path, timeout=120)
        sbprojects.run_git(["switch", "-q", "--detach", req["sha"]], cwd=path)


def start(home, rec):
    """Packages and services of a workspace, side by side."""
    recipe, os_log = rec["recipe"], rec["log"]
    os.makedirs(os.path.dirname(os_log), exist_ok=True)
    fails, times = [], {}
    if not rec["slot"]:
        fails.append("every slot on this machine is in use")

    def one(what):
        t = time.monotonic()
        rc, _ = in_slot(recipe[what], home, rec["slot"], rec["worktree"], os_log)
        times[what] = round(time.monotonic() - t, 1)
        if rc != 0:
            fails.append(f"{what} failed (see {os_log})")
    ts = [threading.Thread(target=one, args=(w,)) for w in ("setup", "up") if recipe.get(w) and not fails]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    rec = {**rec, "state": "failed" if fails else "ready", "why": "; ".join(fails), "times": times,
           "seconds": round(time.time() - rec["since"], 1)}
    put(home, rec)
    if fails and rec["slot"]:       # no more starts here until a rehearsal works again
        ready_store(home)(lambda s: s.pop(rec["key"], None))
    return rec


def mine(home, cwd):
    cwd = os.path.realpath(cwd)
    return next((r for r in live(home) if cwd == os.path.realpath(r["worktree"])
                 or cwd.startswith(os.path.realpath(r["worktree"]) + "/")), None)


def rehearsed_here(home, cwd):
    """`cwd` is a checkout of a project this machine has rehearsed, so of one whose home is elsewhere."""
    rc, common, _ = sbprojects.run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    roots = {v.get("root") for v in sbprojects.read_json(os.path.join(base_dir(home), "ready.json"), {}).values()}
    return rc == 0 and os.path.dirname(common.strip()) in roots


def env_text(home, cwd, wait=900):
    """The services' variables for the workspace in `cwd`, once they're ready."""
    end, again, soon = time.monotonic() + wait, False, time.monotonic() + CLAIM_WAIT
    while True:
        rec = mine(home, cwd)
        if not rec and time.monotonic() < soon and rehearsed_here(home, cwd):
            time.sleep(0.3)       # a quick agent: its start is still on its way from home
            continue
        if not rec:
            raise Trouble("This checkout has no workspace. On the project's own machine use the project's own commands.")
        if rec["state"] == "asleep":
            with locked(os.path.join(base_dir(home), rec["name"] + ".lock")):
                rec = {**rec, "slot": free_slot(home, rec["key"], rec["recipe"], rec["main"]), "since": time.time(),
                       "boot": sbbalance.boot_id(), "state": "starting"}
                put(home, rec)
            rec = start(home, rec)
        if rec["state"] == "failed":
            raise Trouble(f"The services didn't start: {rec['why']}. Work without them if you can, or say so in your answer.")
        if rec["state"] == "ready":
            rc, out = in_slot(rec["recipe"]["env"], home, rec["slot"], rec["worktree"], timeout=60)
            if rc == 0 or again:
                return must((rc, out), "The services don't answer")
            again = True       # stopped while nobody used them, or by a restart of the machine
            with locked(os.path.join(base_dir(home), rec["name"] + ".lock")):
                first = (mine(home, cwd) or {}).get("state") == "ready"       # else another shell is starting them
                rec = {**rec, "since": time.time(), "boot": sbbalance.boot_id(), "state": "starting"}
                if first:
                    put(home, rec)
            if first:
                start(home, rec)
            continue
        if time.monotonic() > end:
            raise Trouble(f"The services aren't ready after {wait // 60} minutes; {rec['log']} shows where they are.")
        time.sleep(0.5)


# ---------- the way back ----------

def not_saved(tree):
    """Files of a checkout Git ignores, without the ones that rebuild themselves: named, so nothing is lost unseen."""
    rows = sbprojects.run_git(["status", "--porcelain", "--ignored"], cwd=tree)[1].splitlines()
    names = [r[3:].strip('"').rstrip("/") for r in rows if r.startswith("!! ")]
    return [n for n in names if not any(fnmatch.fnmatch(part, x) for part in n.split("/") for x in REBUILT)]


def snapshot(rec):
    """One commit with everything in the checkout, its parent the checkout's HEAD, made with an index of its own: the
    agent's index, files and branch stay exactly as they are. (commit, what it holds)."""
    tree = rec["worktree"]
    gd = git(["rev-parse", "--absolute-git-dir"], cwd=tree)
    for old in glob.glob(os.path.join(gd, "treehouse-index*")):       # of a save that a restart cut off
        if time.time() - os.stat(old).st_ctime > 3600:
            os.remove(old)
    idx = os.path.join(gd, f"treehouse-index-{pysecrets.token_hex(4)}")
    try:
        return snapshot_with(rec, tree, gd, idx)
    finally:
        with contextlib.suppress(OSError):
            os.remove(idx)


def snapshot_with(rec, tree, gd, idx):
    with contextlib.suppress(OSError):
        shutil.copy2(os.path.join(gd, "index"), idx)       # keeps the file times: only changed files are read
    head = git(["rev-parse", "HEAD"], cwd=tree)
    big = [f for f in git(["ls-files", "-z", "--others", "--exclude-standard"], cwd=tree).split("\0")
           if f and os.path.isfile(os.path.join(tree, f)) and os.path.getsize(os.path.join(tree, f)) > MAX_FILE]
    e = {"GIT_INDEX_FILE": idx, "GIT_AUTHOR_NAME": "treehouse", "GIT_AUTHOR_EMAIL": "treehouse@localhost",
         "GIT_COMMITTER_NAME": "treehouse", "GIT_COMMITTER_EMAIL": "treehouse@localhost"}
    git(["add", "-A", "--", ".", *(f":(exclude,literal){f}" for f in big)], cwd=tree, env=e)
    t = git(["write-tree"], cwd=tree, env=e)
    changed = git(["diff", "--name-only", head, t], cwd=tree).splitlines()
    info = {"head": head, "tree": t, "branch": git(["branch", "--show-current"], cwd=tree), "uncommitted": len(changed),
            "ignored": not_saved(tree), "big": big}
    msg = (f"Work of {rec['id']} on {rec['machine']}\n\nBranch: {info['branch'] or '(none)'}\nUncommitted: {len(changed)}\n"
           + (f"Not saved, ignored by Git: {', '.join(info['ignored'][:40])}\n" if info["ignored"] else "")
           + (f"Not saved, over {MAX_FILE >> 20} MB: {', '.join(big)}\n" if big else ""))
    return git(["commit-tree", t, "-p", head, "-m", msg], cwd=tree, env=e), info


def push_one(tree, dest, root, spec, ref, lease=None):
    """(worked, answer) of one ref to another linked machine."""
    r = sbprojects.run_git(["push", "-q", "--no-verify", *([f"--force-with-lease={ref}:{lease}"] if lease is not None else []),
                            url(dest, root), f"{spec}:{ref}"], cwd=tree, timeout=300)
    return r[0] == 0, r[2]


def save(home, rec, put_=put):
    """Commits and uncommitted files of a workspace, in home's repository, or while home is off in a repository on another
    of the linked machines. Returns the workspace with "saved"; Trouble when no machine took it."""
    commit, info = snapshot(rec)
    old = rec.get("saved") or {}
    same = all(old.get(k) == info[k] for k in ("head", "tree", "branch"))
    if same and old.get("at") == "home":
        return rec
    ref, notes = f"{AWAY}/{rec['machine']}/{old.get('name') or rec['id']}", []
    ok, err = push_one(rec["worktree"], rec["dest"], rec["root"], commit, ref, old.get("home") or "")
    if not ok and re.search("stale info|rejected|already exists", err):       # not what we left there: keep both
        old = {**old, "name": f"{rec['id']}-{int(time.time())}"}
        notes.append(f"{ref} on {rec['home']} was changed there; kept, and this work saved next to it")
        ref = f"{AWAY}/{rec['machine']}/{old['name']}"
        ok, err = push_one(rec["worktree"], rec["dest"], rec["root"], commit, ref, "")
    at = "home"
    if not ok:
        for name, dest in rec["others"].items():
            safe = f"{DIR_REL}/safe/{rec['name']}.git"
            if same and old.get("at") == name:
                return rec
            # paths over SSH start in the account's home, whatever it's called there
            if far(dest, f"git init -q --bare {shlex.quote(safe)}", timeout=20)[0] == 0 and push_one(
                    rec["worktree"], dest, safe, "+" + commit, ref)[0]:
                at = name
                break
        else:
            raise Trouble(f"no other machine took the work of {rec['id']}: {sbprojects.last_line(err)}")
    elif info["branch"]:
        done, err = push_one(rec["worktree"], rec["dest"], rec["root"], "HEAD", "refs/heads/" + info["branch"])
        if not done:
            notes.append(f"{info['branch']} on {rec['home']} has work of its own; left alone, and this one is in {ref}")
    # "home": what this machine last left there, also while another one is holding newer work
    rec = {**{k: v for k, v in rec.items() if k != "save_error"}, "saved": {**info, "commit": commit, "at": at,
                            "home": commit if at == "home" else old.get("home") or "", "ref": ref, "name": old.get("name") or "", "ts": time.time(),
                            "notes": notes}}
    put_(home, rec)
    return rec


def tick(home, now=None):
    """Every minute: save each workspace, remove the services of one that is gone or asleep. Returns how many are left."""
    now = time.time() if now is None else now
    with locked(os.path.join(base_dir(home), "tick.lock"), wait=False):
        for rec in live(home):
            gone = not os.path.exists(os.path.join(rec["worktree"], ".git"))
            try:
                if not gone:
                    before = (rec.get("saved") or {}).get("commit")
                    rec = save(home, rec, put_=keep_state)
                    if rec["saved"]["commit"] != before:
                        continue
                if rec["state"] == "starting" and now - rec["since"] < 3600:
                    continue
                if gone or rec["state"] == "ready" and now - rec["saved"]["ts"] > SLEEP_AFTER:
                    cwd = rec["main"] if gone else rec["worktree"]
                    if rec["slot"] and rec["state"] != "asleep":
                        must(in_slot(rec["recipe"]["down"], home, rec["slot"], cwd, rec["log"], timeout=300), "stopping it")
                    if gone:
                        forget(home, rec)
                    else:
                        keep_state(home, {**rec, "state": "asleep"}, force=True)
            except (Trouble, OSError, subprocess.SubprocessError) as ex:
                keep_state(home, {**rec, "save_error": str(ex)[:300]})
        rows = live(home)
        for idle, main in {(r["recipe"]["idle"], r["main"]) for r in rows if r["recipe"].get("idle")}:
            run(idle, cwd=main, env=user_env(home), timeout=120)
        return len(rows)


def keep_state(home, rec, force=False):
    """put() from the tick: a start that finished meanwhile keeps its own state."""
    now = sbprojects.read_json(os.path.join(base_dir(home), "live", rec["id"] + ".json"), {})
    put(home, rec if force or not now else {**rec, **{k: now[k] for k in ("state", "slot", "why", "times", "seconds") if k in now}})


def start_timer(home):
    """The tick, once a minute, as a unit of this account; it ends itself when no workspace is left."""
    run("systemctl --user is-active -q treehouse-workspaces.timer || systemd-run --user -q --unit=treehouse-workspaces "
        f"--on-active={SAVE_EVERY} --on-unit-active={SAVE_EVERY} --timer-property=AccuracySec=5s --setenv=PATH=\"$PATH\" "
        f"nice -n 10 {BOX} _workspace-tick", env=user_env(home), timeout=20)


def stop_timer():
    run("systemctl --user stop treehouse-workspaces.timer", timeout=20)


# ---------- home's side ----------

def saved_work(root):
    """What other machines saved in this repository: [{"ref", "id", "machine", "commit", "ts", "text"}], newest first."""
    out = sbprojects.run_git(["for-each-ref", "--sort=-committerdate", AWAY,
                              "--format=%(refname)%00%(objectname)%00%(committerdate:unix)%00%(contents)%01"], cwd=root)[1]
    rows = []
    for x in out.split("\x01"):
        f = x.strip("\n").split("\0")
        if len(f) == 4:
            m, wid = f[0][len(AWAY) + 1:].split("/", 1)
            rows.append({"ref": f[0], "id": wid, "machine": m, "commit": f[1], "ts": int(f[2]), "text": f[3].strip()})
    return rows


def restore(root, wid, home):
    """A new checkout here with saved work exactly as it was: its commits, and the rest uncommitted again."""
    rows = [r for r in saved_work(root) if r["id"] == wid]
    if not rows:
        raise Trouble(f"Nothing saved here is called {wid}. `box workspace` lists what is.")
    path = os.path.join(base_dir(home), "restored", wid)
    if os.path.exists(path):
        raise Trouble(f"{path} is already there.")
    git(["worktree", "add", "-q", "--detach", path, rows[0]["commit"]], cwd=root)
    git(["reset", "-q", "--mixed", "HEAD^"], cwd=path)
    return path


def prune(root, now=None):
    """Drop saved work that is safe elsewhere: a week after everything in it is on a branch here, else after 30 days."""
    now, n = time.time() if now is None else now, 0
    for r in saved_work(root):
        age = now - r["ts"]
        kept = "Uncommitted: 0" in r["text"] and sbprojects.run_git(
            ["for-each-ref", "--contains", r["commit"] + "^", "--count=1", "refs/heads", "refs/remotes"], cwd=root)[1].strip()
        if age > (KEEP_MERGED if kept else KEEP_SAVED):
            n += sbprojects.run_git(["update-ref", "-d", r["ref"], r["commit"]], cwd=root)[0] == 0
    return n


def request(w, root, recipe, to, tree="", sha=""):
    """What another machine needs to know about a project of this one."""
    import sbmulti
    here, key = w.here(), w.origin_key(root)
    rc, u, _ = sbprojects.run_git(["config", "--get", "remote.origin.url"], cwd=root)
    boxes = {n: ip for n, ip in w.boxes.items() if n not in (here, to)}
    return {"name": os.path.basename(root.rstrip("/")), "key": key, "url": u.strip(), "root": root, "tree": tree or root,
            "sha": sha, "recipe": recipe, "base": recipe.get("base") or sbprojects.run_git(
                ["branch", "--show-current"], cwd=root)[1].strip() or "main", "home": here, "to": to,
            "others": {n: sbmulti.ssh_dest(n, ip, w.user, w.home) for n, ip in boxes.items()},
            "dest": (w.known_back(to) or f"{w.user}@{w.boxes.get(here, here)}")}


def on_other(w, name, sub, req, timeout=7200):
    """One of this module's commands on another machine: its last line as JSON, or {"error"}."""
    rc, out = far(w.dest(name), f"{BOX} {sub}", json.dumps(req), timeout)
    lines = out.strip().splitlines()
    try:
        return {**json.loads(lines[-1]), "steps": lines[:-1]}
    except (IndexError, ValueError):
        return {"error": sbprojects.last_line(out) if rc else "no answer"}


def prepare(w, root, name="", write_log=None, say=lambda s: None):
    """Rehearse the project of `root` on machine NAME, or on the one with most free memory that isn't ready."""
    recipe = load(root, w.home)
    if not recipe:
        raise Trouble(f"This project has no {FILE}, so nothing says how its services start.")
    here = w.here()
    if name == here:
        raise Trouble("A rehearsal runs on another machine, never on this one.")
    import sbmulti
    numbers = {r["name"]: r["data"] for r in w.numbers(here, []) if r["data"]}
    rows = [{"name": n, "data": d} for n, d in numbers.items() if n != here and (
        n == name if name else not sbmulti.transfer_reason(numbers[here], d) and sbmulti.score(d) > 0)]
    infos, rid = w.refresh([r["name"] for r in rows], 20), recipe_id(recipe)
    key = w.origin_key(root)
    now = contents_id(root, recipe, recipe.get("base") or "HEAD")

    def due(n):
        """Never rehearsed, not with these settings, or what the project's commands read has changed since yesterday."""
        x = (infos[n].get("workspaces") or {}).get(key) or {}
        return x.get("recipe") != rid or x["contents"] != now and time.time() - x["ts"] > REFRESH_EVERY
    rows = [r for r in rows if r["name"] in infos and (name or fits(r["data"], recipe["memory_gb"]) and due(r["name"]))]
    if not rows:
        return {"error": f"{name} doesn't answer" if name else "every machine with room is ready"}
    to = min(rows, key=lambda r: (-(r["data"].get("mem_avail_b") or 0), r["name"]))["name"]
    say(f"Rehearsing on {to}")
    ans = on_other(w, to, "_workspace-rehearse", request(w, root, recipe, to))
    w.refresh([to], 20)
    if write_log:
        write_log(w.home, {"ts": time.time(), "tool": "prepare", "title": os.path.basename(root), "from": here, "to": "", "on": to,
                           "why": f"{to} rehearsed this project ({ans['seconds']} s) and can take its agents" if ans.get("ts")
                           else f"{to} can't take this project's agents yet: {ans.get('error')}"})
    return {**ans, "on": to}


# ---------- numbers ----------

KEY_RE = re.compile(r"[a-z][a-z0-9-]{0,40}")


def reserve(root, key, number, who, remote="origin"):
    """Take one number for everyone who shares the origin: a ref that is only made when it isn't there. True: ours; False:
    someone has it. Trouble when the origin can't be asked. The ref holds the number, the branch and the time only."""
    if not KEY_RE.fullmatch(key) or not re.fullmatch(r"\d{1,20}", str(number)):
        raise Trouble("A claim is a name and a number.")
    ref, me = f"{CLAIMS}/{key}/{number}", "treehouse <treehouse@localhost>"
    now = int(time.time())
    # nobody else can make the same object, so "already there" can never look like "ours"
    body = f"tree {git(['hash-object', '-t', 'tree', '-w', '/dev/null'], cwd=root)}\nauthor {me} {now} +0000\n" \
           f"committer {me} {now} +0000\n\n{key} {number}\n\nBranch: {who}\nId: {pysecrets.token_hex(8)}\n"
    r = subprocess.run(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=root, input=body, capture_output=True, text=True)
    obj = r.stdout.strip()
    rc, _, err = sbprojects.run_git(["push", "-q", "--no-verify", f"--force-with-lease={ref}:", remote, f"{obj}:{ref}"],
                                    cwd=root, timeout=60)
    rc2, there, err2 = sbprojects.run_git(["ls-remote", remote, ref], cwd=root, timeout=60)
    if rc2 != 0:       # we may or may not have it: not handed out, and nobody else can get it either
        raise Trouble("The project's origin doesn't answer, so no number can be claimed safely. Try again in a minute; "
                      "don't pick one yourself. " + sbprojects.last_line(err or err2))
    if there.startswith(obj):
        return True
    if there.strip():
        return False
    raise Trouble("The origin refused the claim: " + sbprojects.last_line(err))


def claims(root, key, remote="origin"):
    rc, out, err = sbprojects.run_git(["ls-remote", remote, f"{CLAIMS}/{key}/*"], cwd=root, timeout=60)
    if rc != 0:
        raise Trouble("The project's origin doesn't answer: " + sbprojects.last_line(err))
    return {ln.rsplit("/", 1)[-1] for ln in out.splitlines()}


def claim(root, home, key, number=""):
    """A number nobody else has. number: exactly this one, for a project's own script that works out the next (it tries
    a higher one when this is refused). Else the project file's `claim` command says which are free here."""
    who = sbprojects.run_git(["branch", "--show-current"], cwd=root)[1].strip() or "(no branch)"
    if number:
        if os.environ.get("TREEHOUSE_CLAIMING") == key:      # the project's own script, run from below: reserved there
            return number
        return number if reserve(root, key, number, who) else ""
    rec = mine(home, root)
    main = os.path.dirname(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root))
    recipe = rec["recipe"] if rec else load(root, home) or load(main, home) or {}
    cmd = (recipe.get("claim") or {}).get(key)
    if not cmd:
        where = rec["home"] if rec else "the project's own machine"
        raise Trouble(f"No {key} number can be claimed here: this project hands them out only on {where}. Don't pick one "
                      f"yourself; stop, and say in your answer that the work needs one from {where}.")
    taken = claims(root, key)
    for _ in range(500):
        n = must(run(cmd, cwd=root, env=user_env(home, TREEHOUSE_CLAIMING=key), timeout=60), f"`{cmd}` failed").strip().splitlines()[-1].strip()
        if n not in taken and reserve(root, key, n, who):
            return n
        taken.add(n)
    raise Trouble("No free number found.")


def drop_claim(root, key, number, remote="origin"):
    """Give a number back. Only by hand, never by age or because it has landed: its branch may be on a machine that is off,
    and a machine that hasn't fetched the landed one would take the number again."""
    ref = f"{CLAIMS}/{key}/{number}"
    return sbprojects.run_git(["push", "-q", "--no-verify", remote, ":" + ref], cwd=root, timeout=60)[0] == 0


# ---------- `box workspace` ----------

def report(home, cwd):
    """Everything `box workspace` shows, for the project in `cwd` where that matters."""
    rc, common, _ = sbprojects.run_git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd)
    return {"ready": sbprojects.read_json(os.path.join(base_dir(home), "ready.json"), {}),
            "live": [{k: v for k, v in r.items() if k != "recipe"} for r in live(home)],
            "saved": saved_work(os.path.dirname(common.strip())) if rc == 0 else []}


def report_text(r):
    import sbmulti
    out = [f"Ready for {k.rsplit('/', 1)[-1]} since {sbmulti.ago(v['ts'])} (start {sum(v['times'].values()):.0f} s in the rehearsal)."
           for k, v in r["ready"].items()]
    for x in r["live"]:
        s = x.get("saved") or {}
        out.append(f"Workspace {x['id']}: {x['state']}, {x['worktree']}, " + (
            f"saved to {x['home'] if s['at'] == 'home' else s['at']} {sbmulti.ago(s['ts'])}" if s else "not saved yet")
            + (f". Not saved, ignored by Git: {', '.join(s['ignored'][:8])}" if s.get("ignored") else "")
            + "".join(f". {n}" for n in s.get("notes") or []) + (f". {x['save_error']}" if x.get("save_error") else ""))
    out += [f"Saved from {x['machine']} {sbmulti.ago(x['ts'])}: {x['id']} (open it: box workspace restore {x['id']})"
            for x in r["saved"][:20]]
    return "\n".join(out) or "No workspaces here, and no work saved from other machines."


def add_parsers(s, sb, cfg, user, home, t3_add):
    """The argparse hook lib/sbboxcli.py calls. t3_add(path, name): add a project to T3 here."""
    def world():
        import sbplace
        return sbplace.World(sb, cfg, user, home)

    def data():
        import sbmulti
        return sbmulti.local_summary(sb, "", cfg)

    def told(fn):
        """Trouble is for the reader: one line, exit 1."""
        def go(a):
            try:
                return fn(a)
            except Trouble as ex:
                sys.exit(f"box workspace: {ex}")
        return go

    def answer(fn):
        """The commands other machines run: JSON on the last line, also when it didn't work."""
        def go(a):
            try:
                req = json.loads(sys.stdin.read())
                out = fn(a, req) or {}
            except (Trouble, OSError, KeyError, ValueError, subprocess.SubprocessError) as ex:
                out = {"error": str(ex)[:300] if isinstance(ex, Trouble) else f"{type(ex).__name__}: {ex}"[:300]}
            print(json.dumps(out))
            return None
        return go

    @told
    def main(a):
        cwd = os.getcwd()
        if a.op == "env":
            print(env_text(home, cwd))
        elif a.op == "claim":
            if not a.args:
                raise Trouble("Which kind of number? box workspace claim migration")
            root = git(["rev-parse", "--show-toplevel"], cwd=cwd)
            if a.drop:
                sys.exit(0 if len(a.args) == 2 and drop_claim(root, *a.args) else 1)
            n = claim(root, home, *a.args[:2])
            if not n:
                print(f"box workspace: {a.args[0]} {a.args[1]} is taken; try the next one.", file=sys.stderr)
                sys.exit(3)       # 1 is anything else: a script must not go on to the next number then
            print(n)
        elif a.op == "save":
            rec = mine(home, cwd)
            if not rec:
                raise Trouble("This checkout isn't a workspace.")
            print(report_text({"ready": {}, "live": [save(home, rec)], "saved": []}))
        elif a.op == "restore":
            root = os.path.dirname(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd))
            print(restore(root, (a.args or [""])[0], home))
        elif a.op == "prepare":
            import sbplace
            root = os.path.dirname(git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=cwd))
            r = prepare(world(), root, (a.args or [""])[0], sbplace.write_log, print)
            print(json.dumps(r) if a.json else r.get("error") or f"{r['on']} is ready: {r['seconds']} s, {r['times']}")
            sys.exit(1 if r.get("error") else 0)
        else:
            r = report(home, cwd)
            print(json.dumps(r) if a.json else report_text(r))

    def background_prepare(a):
        import sbplace
        root = json.loads(sys.stdin.read())["root"]
        with contextlib.suppress(Trouble):
            prune(root)
            prepare(world(), root, "", sbplace.write_log)

    def go(a):
        import sbplace
        req = json.loads(sys.stdin.read())
        w, asked = world(), time.time()
        full = request(w, req["root"], load(req["tree"], home) or load(req["root"], home), a.name, req["tree"], req["sha"])
        r = on_other(w, a.name, "_workspace-arrive", {**full, "age": time.time() - asked}, 1800)
        sbplace.write_log(home, {"ts": time.time(), "tool": "workspace", "title": r.get("id") or os.path.basename(req["root"]), "from": w.here(),
                                 "to": "", "on": a.name, "why": f"its services were ready after {r['seconds']} s" if r.get("state") == "ready"
                                 else f"its services aren't running: {r.get('why') or r.get('error') or 'no checkout came'}"})

    def tick_(a):
        with contextlib.suppress(Trouble):
            if not tick(home):
                stop_timer()
    x = s.add_parser("workspace", help="projects that need a database or an app, on other machines: what's ready and saved, "
                                       "and in a workspace its variables (box help workspaces)")
    x.add_argument("op", nargs="?", choices=("list", "prepare", "env", "claim", "save", "restore"))
    x.add_argument("args", nargs="*")
    x.add_argument("--drop", action="store_true", help="claim: give the number back")
    x.add_argument("--json", action="store_true")
    x.set_defaults(fn=main)
    s.add_parser("_workspace-prepare").set_defaults(fn=background_prepare)
    s.add_parser("_workspace-tick").set_defaults(fn=tick_)
    s.add_parser("_workspace-rehearse").set_defaults(fn=answer(
        lambda a, req: rehearse(home, req, user, data, t3_add, lambda t: print(t, flush=True))))
    s.add_parser("_workspace-arrive").set_defaults(fn=answer(lambda a, req: {k: v for k, v in (
        arrive(home, req, user, timer=lambda: start_timer(home)) or {}).items() if k != "recipe"}))
    s.add_parser("_workspace-volume").set_defaults(fn=lambda a: send_volume(home, json.loads(sys.stdin.read()), sys.stdout.buffer))
    x = s.add_parser("_workspace-go")
    x.add_argument("name")
    x.set_defaults(fn=go)

