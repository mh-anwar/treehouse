"""Multi-box: see every treehouse box's load and run heavy work on whichever has room.

  box boxes [--json]                         load on each machine in BOXES, whether you can reach it, the best pick
  box boxes setup                            (re)connect your account on the other machines now: T3 links, GitHub
  box boxes login claude|codex|gh --on NAME [--code X | --wait]   log an agent in on another machine (device login)
  box run [--anywhere|--on NAME] [--shards N] [--prep CMD] [--back PATH]... [--git] -- CMD...
                                             run CMD on the least busy machine: sync this project there
                                             (incrementally), stream the output back, exit with CMD's code

Design (docs/multibox.md):
- Load comes from each machine's existing GET /api/box (sharedbox-web, port WEB_PORT, answers only boxes in BOXES),
  so `box boxes` costs one small HTTP call per box and no SSH.
- Work runs over plain SSH as the same user on the other machine. Destination: a Host in ~/.ssh/config whose
  HostName is the machine's IP (the owner account's alias, or the `Host <box>` block federation writes for every friend,
  with their per-user ~/.ssh/id_treehouse key and pinned host keys: lib/sbfed.py), else ~/.sharedbox/boxes.json {"name": "user@host"}, else
  <same username>@<tailscale ip> (what the provisioner sets up for friends).
- The project goes to a persistent mirror on the other machine (~/.sharedbox/mirror/<slug>), synced with rsync
  using the project's .gitignore files as the filter: only source changes travel, and the other machine's own
  node_modules/.venv/build outputs (ignored, so excluded) survive between runs instead of being re-copied.
- `--prep CMD` (e.g. "npm ci") runs there only when the lockfiles or CMD change.
- Anything wrong before CMD starts there (no BOXES, box down, no SSH, sync failed) -> run here instead, through
  `box heavy`, with one line on stderr saying why. Never fails *because* another machine exists.
Stdlib only. Every function that touches the network or a subprocess takes its inputs explicitly so the
planning logic (score, pick, shard plan, rsync/ssh argv, remote script) is unit-testable without either.
"""

import hashlib
import json
import math
import os
import re
import shlex
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

API_TIMEOUT = 3
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4", "-o", "StrictHostKeyChecking=accept-new"]
LOCKFILES = ("package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb", "bun.lock", "uv.lock", "poetry.lock",
             "requirements.txt", "requirements-dev.txt", "Pipfile.lock", "Cargo.lock", "go.sum", "Gemfile.lock",
             "composer.lock")
# never copied when the folder isn't a git repo (no .gitignore to go by); rebuilt on the other side instead
NONGIT_EXCLUDES = ("node_modules", ".venv", "venv", "__pycache__", "target", ".next", ".cache", "dist", "build",
                   ".pytest_cache", ".mypy_cache", ".turbo", ".gradle")
# --prep auto (the default): install the project's dependencies on the other machine, picked by its lockfile
AUTO_PREP = [("pnpm-lock.yaml", "pnpm install --frozen-lockfile --prefer-offline"),
             ("bun.lock", "bun install --frozen-lockfile"), ("bun.lockb", "bun install --frozen-lockfile"),
             ("package-lock.json", "npm ci --prefer-offline --no-audit --no-fund"),
             ("yarn.lock", "corepack yarn install --immutable || yarn install --frozen-lockfile"),
             ("uv.lock", "uv sync --frozen"), ("poetry.lock", "poetry install --no-interaction")]
REMOTE_BEAT = 1.5   # another machine must have this many times our free capacity...
REMOTE_MIN = 1.0    # ...and at least this many free (speed-weighted) cores more, to be worth a sync
SESSION_CORES = 0.5  # what one agent session is expected to use: most of its life it waits for the model, then runs a
#                      build or a test suite. Load alone calls a machine full of sessions that are thinking "idle".
PENDING_CORES = 1.0  # work just placed there that its load doesn't show yet (a session about to install and test)
CORE_MEM_GB = 1.5    # memory one busy core needs (compilers, test workers, browsers): free memory caps the cores
PERSON_CORES = 2     # held back on a machine someone is using right now, or PERSON_SHARE of its cores if that's more:
PERSON_SHARE = 0.15  # the person waiting at the screen comes before an agent that could run elsewhere
TTY_ACTIVE_S = 600   # a terminal nobody typed in for this long doesn't count as a person


class _DirectOpener:
    """urllib straight to the tailnet, never a proxy. Built at the first request, not at import: building it loads
    the TLS CA bundle (~12 ms of CPU), which every per-minute timer that only imports this module paid on each run."""
    _opener = None

    def open(self, *args, **kwargs):
        if _DirectOpener._opener is None:
            _DirectOpener._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        return _DirectOpener._opener.open(*args, **kwargs)


_OPENER = _DirectOpener()


# ---------- load ----------

def speeds(cfg):
    """BOX_SPEED="oakbox=0.45 ..." (optional): per-core speed relative to 1.0, so an old i3 doesn't look
    as roomy as its idle cores suggest. Unknown/bad entries -> 1.0."""
    out = {}
    for item in re.split(r"[\s,]+", str(cfg.get("BOX_SPEED") or "")):
        name, _, v = item.partition("=")
        try:
            f = float(v)
        except ValueError:
            continue
        if name and 0.05 <= f <= 10:
            out[name.strip().lower()] = f
    return out


def local_summary(sb, name, cfg=None):
    """This machine's numbers, in the same shape as a peer's /api/box answer."""
    import sbcheckq
    cfg = cfg or {}
    b = sb.box_load()
    mem = round(100 * (1 - b["mem_avail"] / b["mem_total"]), 1) if b["mem_total"] else None
    free = round(100 * b["disk_free"] / b["disk_total"], 1) if b.get("disk_total") else None
    return {"v": 1, "name": name, "ncpu": b["ncpu"], "load1": round(b["loadavg"][0], 2), "level": b["level"],
            "disk_free_b": b.get("disk_free"), "disk_total_b": b.get("disk_total"), "psi_io": b.get("psi_io"),
            "psi_io_full": b.get("psi_io_full"),
            "mem": mem, "disk_free": free, "checks": sbcheckq.checks_summary(sbcheckq.read_state()),
            "psi_mem": round(b["psi_mem"], 1), "load5": round(b["loadavg"][1], 2), "mem_avail_b": b["mem_avail"],
            "mem_total_b": b["mem_total"], "maintenance": in_maintenance(sb, name, here=True), **session_numbers(sb, cfg)}


def in_maintenance(sb, name, here=False, now=None):
    """Planned work on machine NAME right now (`box maintenance on`): it gets no new work, whoever asks. From this machine's
    list of marks (lib/sharedbox-recovery, every minute); here: this machine's own mark too, which counts at once."""
    import sbrecovery
    now = time.time() if now is None else now
    folder = os.path.join(sb.STATE_DIR, "recovery")
    marks = sb.read_json(os.path.join(folder, "maintenance-view.json"), {})
    until = marks.get(name) if isinstance(marks, dict) else 0
    if isinstance(until, (int, float)) and until > now:
        return True
    own = sb.read_json(os.path.join(folder, "maintenance.json"), None) if here else None
    return sbrecovery.mark_active(sbrecovery.clean_mark(own, now), now)


def session_numbers(sb, cfg):
    """What load doesn't say: how many agent sessions this machine has (every account) and whether a person is using
    it now. Part of both local_summary and /api/box, so every machine is judged by the same numbers."""
    try:
        agents = sb.agent_sessions()
    except OSError:
        agents = None
    link = local_link()
    return {"agents": agents, "person": person_here(sb, cfg), "wifi": link["kind"] == "wifi", "link": link}


LINK_MAX = 90       # seconds, six times the /api/box cache lifetime
SLOW_REPLY = 250    # ms for the existing status request, including time spent waiting on the peer
DISK_FULL_PSI = 25  # percent of the last minute all active work waited on disk
DISK_MIN = 15       # percent free for a new checkout
DISK_MIN_B = 4 << 30


def local_link(routes="/proc/net/route", net="/sys/class/net", wireless="/proc/net/wireless", now=None):
    """Linux's live IPv4 default route. Export measurements only, never an interface name, address or network name."""
    def read(path):
        try:
            with open(path, errors="replace") as f:
                return f.read().strip()
        except OSError:
            return ""

    ways = []
    for row in read(routes).splitlines()[1:]:
        r = row.split()
        if len(r) < 8 or r[1] != "00000000" or r[7] != "00000000" or not r[6].isdigit():
            continue
        try:
            flags = int(r[3], 16)
        except ValueError:
            continue
        path = os.path.join(net, r[0])
        if flags & 1 and not flags & 0x200 and read(os.path.join(path, "carrier")) != "0":
            ways.append((int(r[6]), r[0]))
    out = {"kind": "unknown", "at": int(time.time() if now is None else now)}
    if not ways:
        return out
    # Equal-cost routes can use either interface. Keep the less favourable measurements.
    metric = min(ways)[0]
    for cost, name in ways:
        if cost != metric:
            continue
        path = os.path.join(net, name)
        if any(os.path.isdir(os.path.join(path, part)) for part in ("wireless", "phy80211")):
            out["kind"] = "wifi"
            for row in read(wireless).splitlines():
                iface, _, values = row.partition(":")
                fields = values.split()
                if iface.strip() == name and len(fields) >= 3 and re.fullmatch(r"-[0-9]{1,3}[.]?", fields[2]):
                    dbm = int(fields[2].rstrip("."))
                    if -120 <= dbm < 0:
                        out["dbm"] = min(dbm, out.get("dbm", 0))
        elif read(os.path.join(path, "type")) == "1" and os.path.exists(os.path.join(path, "device")):
            if out["kind"] != "wifi":
                out["kind"] = "wired"
            rate = read(os.path.join(path, "speed"))
            if rate.isdigit() and 0 < int(rate) <= 1_000_000:
                out["mbps"] = min(int(rate), out.get("mbps", 1_000_000))
    return out


def clean_link(link):
    """Only the aggregate measurements are trusted. A malformed sample cannot count as a fresh one."""
    if not isinstance(link, dict) or link.get("kind") not in ("wired", "wifi", "unknown"):
        return {}
    out = {"kind": link["kind"]}
    for key, low, high in (("at", 1, 1e12), ("dbm", -120, -1), ("mbps", 1, 1_000_000)):
        v = link.get(key)
        if type(v) in (int, float) and low <= v <= high:
            out[key] = v
        elif key in link:
            return {}
    return out


def link_kind(d):
    link = d.get("link")
    kind = link.get("kind") if isinstance(link, dict) else None
    if kind in ("wired", "wifi"):
        return kind
    return "wifi" if d.get("wifi") is True else "unknown"


def link_reason(d, bulk=False, now=None):
    """Why automatic work should avoid this link. Old peers can still answer with just the Wi-Fi flag."""
    if "link" in d:
        link = clean_link(d["link"])
        now = time.time() if now is None else now
        if not link.get("at") or not -30 <= now - link["at"] <= LINK_MAX:
            return "the network reading is missing or out of date"
        if link.get("dbm", 0) <= -75:
            return "the Wi-Fi signal is weak"
        if link.get("mbps", 100) < 100:
            return "the cable link is slow"
    if d.get("reply_ms", 0) >= SLOW_REPLY:
        return "the machine answered slowly"
    if bulk and link_kind(d) == "wifi":
        return "a large transfer would use Wi-Fi"
    return ""


def disk_reason(d, minimum=DISK_MIN):
    """Both the space for dependencies and the machine's own reserve must fit."""
    if (d.get("psi_io_full") or 0) >= DISK_FULL_PSI:
        return "all active work stalled on disk for at least a quarter of the last minute"
    free, total, pct = d.get("disk_free_b"), d.get("disk_total_b"), d.get("disk_free")
    if (pct is not None and pct < minimum) or (free is not None and (free < DISK_MIN_B or total and 100 * free < minimum * total)):
        return "it has too little disk space for a new checkout"
    return ""


def transfer_reason(source, dest, bulk=True, now=None):
    """The path includes both ends, even when the receiver has plenty of CPU."""
    if dest.get("maintenance") is True:
        return "it is in maintenance"
    if bulk and (source.get("psi_io_full") or 0) >= DISK_FULL_PSI:
        return "this machine is waiting on disk"
    return disk_reason(dest) or link_reason(dest, bulk, now) or link_reason(source, bulk, now)


def person_here(sb, cfg, procnet="/proc/net", proc="/proc", now=None):
    """Someone has T3 open on this machine or typed in an SSH terminal in the last TTY_ACTIVE_S seconds. T3s linked
    to each other hold connections too, so the other machines' addresses don't count, and this machine's own only do
    when it has a public site (visitors reach T3 through its gate, from this machine's own address)."""
    peers, mine = set(sb.boxes(cfg).values()), sb.tailscale_ip4()
    peers.add(mine)
    if sb.public_mode(cfg):
        peers.discard(mine)
    import pwd
    import sbdbidle
    owner = str(cfg.get("OWNER_T3_PORT") or "").strip()
    ports = {int(owner) if owner.isdigit() else 3773}     # everyone's T3: the owner account, then each friend's first port
    site = str(cfg.get("OWNER_SITE_T3") or "").split()    # and the one the site opens for the owner instead
    ports |= {int(site[0])} if site and site[0].isdigit() else set()
    first = sb.cfg_int(cfg, "FRIEND_UID_MIN") if cfg.get("FRIEND_UID_MIN") else None
    if first:
        ports |= {sb.port_range(cfg, u.pw_uid)[0] for u in pwd.getpwall() if first <= u.pw_uid < 60000}
    for name in ("tcp", "tcp6"):
        try:
            with open(os.path.join(procnet, name)) as f:
                rows = f.read().splitlines()[1:]
        except OSError:
            continue
        for ln in rows:
            c = ln.split()
            if len(c) > 3 and c[3] == "01" and int(c[1].rsplit(":", 1)[-1], 16) in ports \
                    and sbdbidle._addr(c[2])[0] not in peers:
                return True
    now = now or time.time()
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return False
    for pid in pids:
        try:
            with open(os.path.join(proc, pid, "cmdline"), "rb") as f:
                m = re.match(rb"sshd[^:]*: [^ ]+@(pts/\d+)", f.read(200))
            if m and now - os.stat("/dev/" + m.group(1).decode()).st_atime < TTY_ACTIVE_S:
                return True
        except OSError:
            continue
    return False


def self_name_of(sb, boxes):
    """This machine's name in BOXES (by its Tailscale IP), else its short hostname."""
    my_ip = sb.tailscale_ip4()
    return next((n for n, ip in boxes.items() if ip == my_ip), socket.gethostname().split(".")[0])


def auto_prep(root):
    """The dependency install for --prep auto, from the project's lockfile ("" when there's none to run)."""
    for name, cmd in AUTO_PREP:
        if os.path.exists(os.path.join(root, name)):
            return cmd
    return ""


def _num(v, kind=float):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(v)
    if not math.isfinite(v) or not 0 <= v <= 1 << 60:
        raise ValueError(v)
    return kind(v)


def clean_box(d):
    """A peer's answer with every field this machine uses checked: numbers are numbers, text is printable, `level`
    one of three words. A peer that sends anything else (another version, or whatever someone made listen on its
    web port) is "odd", never a crash of `box run` / `box boxes`. None when it can't be used."""
    if not isinstance(d, dict) or type(d.get("v")) is not int or d["v"] != 1:
        return None
    try:
        out = dict(d)
        out.pop("reply_ms", None)     # only the caller can measure this
        if "link" in out:
            out["link"] = clean_link(out["link"])
        for k in ("load5", "psi_io", "psi_io_full", "psi_mem", "disk_free_b", "disk_total_b", "mem_avail_b", "mem_total_b", "agents"):
            if out.get(k) is not None:
                out[k] = _num(out[k], int if k == "agents" else float)
        for k, kind in (("ncpu", int), ("load1", float), ("mem", float), ("disk_free", float)):
            if out.get(k) is not None:
                out[k] = _num(out[k], kind)
        if (out.get("ncpu") or 0) > 4096 or any((out.get(k) or 0) > 100 for k in ("mem", "disk_free", "psi_io", "psi_io_full", "psi_mem")):
            return None
        if out.get("level") not in (None, "", "calm", "moderate", "busy"):
            out["level"] = ""
        c = out.get("checks")
        if c is not None:
            if not isinstance(c, dict):
                raise ValueError(c)
            out["checks"] = {k: _num(v, int) for k, v in c.items() if k in ("slots", "holding", "running", "waiting")
                             and v is not None}
        for k, v in list(out.items()):
            if isinstance(v, str):
                out[k] = "".join(ch if ch.isprintable() else "?" for ch in v)[:200]   # no terminal escapes
        return out
    except (ValueError, TypeError, OverflowError):
        return None


def fetch_box(ip, port, timeout=API_TIMEOUT):
    """A peer's /api/box as a dict, or (None, why)."""
    try:
        start = time.monotonic()
        with _OPENER.open(f"http://{ip}:{port}/api/box", timeout=timeout) as r:
            body = r.read(16385)
        elapsed = round(1000 * (time.monotonic() - start))
        d = json.loads(body) if len(body) <= 16384 else None
        d = clean_box(d)
        if d:
            import sbcommon
            d["reply_ms"] = elapsed
            # its own word, or a mark set for it from another machine (one that can't say so itself)
            d["maintenance"] = d.get("maintenance") is True or in_maintenance(sbcommon, d.get("name"))
            return d, ""
        return None, "odd answer"
    except urllib.error.HTTPError as ex:
        return None, {403: "doesn't list this machine in BOXES", 404: "needs a treehouse update"}.get(ex.code,
                                                                                                  f"error {ex.code}")
    except Exception:  # noqa: BLE001 - refused, timeout, bad JSON: all "down"
        return None, "not reachable"


def used_cores(d, pending=0.0):
    """Cores to count as taken: the load (the 5-minute average holds it up between two test runs), or what the
    sessions already there will use when that is more, plus `pending` cores of work placed there too recently to show."""
    load = d.get("load1") or 0.0
    load5 = d.get("load5")
    if isinstance(load5, (int, float)) and not isinstance(load5, bool):
        load = max(load, (load + load5) / 2)
    agents = d.get("agents")
    expected = agents * SESSION_CORES if isinstance(agents, int) and not isinstance(agents, bool) else 0.0
    return max(load, expected) + max(0.0, pending)


WIFI_SHARE = 0.5     # checkouts, dependencies and results have to travel: a machine on Wi-Fi counts for half its room


def score(d, speed=1.0, pending=0.0, *, local=False, now=None):
    """Room for more work, in speed-weighted cores; 0 when the machine shouldn't take more. d: a machine's numbers
    (local_summary or /api/box; fields an older treehouse leaves out aren't judged). pending: cores of work already
    sent there that its numbers don't show yet, so several starts in a row spread out instead of all picking the
    machine that was emptiest a moment ago."""
    if not d or d.get("maintenance") is True or disk_reason(d) or not local and link_reason(d, now=now):
        return 0.0
    ncpu = d.get("ncpu") or 0
    mem = d.get("mem")
    if not ncpu or (isinstance(mem, (int, float)) and mem >= 90):
        return 0.0
    free = ncpu - used_cores(d, pending)
    if d.get("person") is True:
        free -= max(PERSON_CORES, ncpu * PERSON_SHARE)
    avail, total = d.get("mem_avail_b"), d.get("mem_total_b")
    if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (avail, total)):
        gb = 1 << 30
        spare = avail / gb - max(2.0, total / gb * 0.1)   # the machine keeps this much free for everyone
        free = min(free, spare / CORE_MEM_GB - max(0.0, pending))
    free = max(0.0, free) * speed
    if not local and (link_kind(d) == "wifi" or d.get("reply_ms", 0) >= 100):
        free *= WIFI_SHARE
    free *= {"busy": 0.3, "moderate": 0.7}.get(d.get("level"), 1.0)
    if (d.get("psi_io") or 0) >= 50:
        free *= 0.5
    c = d.get("checks")
    if isinstance(c, dict) and c.get("slots"):  # a full check queue: a new check would only wait there
        open_slots = c["slots"] - (c.get("holding") or 0) - (c.get("waiting") or 0)
        free = 0.0 if open_slots <= 0 else min(free, open_slots * ncpu / c["slots"] * speed)
    return round(free, 2)


def pick(rows, self_name):
    """The machine to run on: the best reachable one, but only leave this machine when another clearly has more room
    (a sync costs time). rows: [{"name", "score", "ok"}]. Returns a name."""
    here = next((r for r in rows if r["name"] == self_name), None)
    here_s = here["score"] if here else 0.0
    best = min((r for r in rows if r["ok"] and r["name"] != self_name), key=lambda r: (-r["score"], r["name"]), default=None)
    if best and best["score"] >= here_s * REMOTE_BEAT and best["score"] - here_s >= REMOTE_MIN:
        return best["name"]
    return self_name


def plan_shards(n, rows, self_name):
    """Spread N shards over boxes in proportion to free capacity (largest remainder). Always at least one machine;
    this machine gets whatever nobody else has room for. Returns [(shard_index, box_name)]."""
    usable = sorted((r for r in rows if r["ok"] or r["name"] == self_name), key=lambda r: (r["name"] != self_name, r["name"]))
    total = sum(r["score"] for r in usable)
    if total <= 0:
        return [(i, self_name) for i in range(n)]
    quota = [(r["name"], n * r["score"] / total) for r in usable]
    counts = {name: int(q) for name, q in quota}
    left = n - sum(counts.values())
    for name, q in sorted(quota, key=lambda x: (x[1] - int(x[1]), x[0] == self_name), reverse=True)[:left]:
        counts[name] += 1
    out, i = [], 0
    for name, _ in quota:
        for _ in range(counts[name]):
            out.append((i, name))
            i += 1
    return out


# ---------- ssh identity ----------

def ssh_dest(name, ip, user, home, ssh_g=None):
    """How to reach box `name` (see module doc). ssh_g(name) -> `ssh -G name` output (injectable for tests)."""
    try:
        with open(os.path.join(home, ".sharedbox", "boxes.json")) as f:
            d = json.load(f).get(name)
        if isinstance(d, str) and re.fullmatch(r"[A-Za-z0-9._@-]{1,100}", d) and not d.startswith("-"):
            return d
    except (OSError, ValueError, AttributeError):
        pass
    try:
        out = ssh_g(name) if ssh_g else subprocess.run(["ssh", "-G", name], capture_output=True, text=True,
                                                         timeout=5).stdout
        if re.search(rf"^hostname {re.escape(ip)}$", out, re.M):
            return name
    except (OSError, subprocess.TimeoutExpired):
        pass
    return f"{user}@{ip}"


def ssh_ok(dest):
    try:
        return subprocess.run(["ssh", *SSH_OPTS, "-o", "ConnectTimeout=3", dest, "true"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=8).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


# ---------- survey ----------

def survey(sb, cfg, user, home, check_ssh=True, pending=None):
    """One row per box in BOXES: numbers, score, reachability. Peers are asked in parallel."""
    boxes = sb.boxes(cfg)
    my_ip = sb.tailscale_ip4()
    self_name = next((n for n, ip in boxes.items() if ip == my_ip), socket.gethostname().split(".")[0])
    sp, port = speeds(cfg), cfg.get("WEB_PORT", "8090")
    rows = [{"name": self_name, "ip": my_ip or "", "here": True, "ok": True, "why": "",
             "data": local_summary(sb, self_name, cfg), "dest": ""}]
    lock = threading.Lock()

    def ask(name, ip):
        d, why = fetch_box(ip, port)
        dest = ssh_dest(name, ip, user, home)
        ok = bool(d) and (ssh_ok(dest) if check_ssh else True)
        if d and not ok:
            why = f"no SSH login for you there ({dest})"
        with lock:
            rows.append({"name": name, "ip": ip, "here": False, "ok": ok, "why": why, "data": d, "dest": dest})
    ts = [threading.Thread(target=ask, args=(n, ip), daemon=True) for n, ip in boxes.items() if n != self_name]
    for t in ts:
        t.start()
    for t in ts:
        t.join(12)
    with lock:
        rows = list(rows)
    rows.sort(key=lambda r: (not r["here"], r["name"]))
    source, now = rows[0]["data"], time.time()
    for r in rows:
        # Keep SSH reachability separate: an explicit --on is still the caller's choice.
        if r["ok"] and not r["here"]:
            r["why"] = transfer_reason(source, r["data"], now=now)
        r["score"] = 0.0 if not r["ok"] or r["why"] else score(
            r["data"], sp.get(r["name"], 1.0), (pending or {}).get(r["name"], 0), local=r["here"], now=now)
    return rows, self_name


def t3_link_trouble(sb, home, me, names, now=None):
    """Your T3 links from here that keep failing, and what the fixing agent made of them (lib/sblinkfix.py)."""
    import sblinkfix
    links = sb.read_json(os.path.join(home, ".sharedbox", "t3-links.json"), {}) or {}
    return sblinkfix.own_view(links, me, names, sb.read_json(sblinkfix.STATUS, {}) or {}, now or time.time())


def ago(ts, now=None):
    d = max(0, (now or time.time()) - float(ts or 0))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{int(d // n)}{unit} ago"
    return "just now"


def cmd_boxes(sb, cfg, user, home, as_json=False):
    import sblinkfix
    rows, me = survey(sb, cfg, user, home)
    best = pick(rows, me)
    links = t3_link_trouble(sb, home, me, [r["name"] for r in rows])
    if as_json:
        print(json.dumps({"here": me, "best": best, "boxes": [
            {k: r[k] for k in ("name", "ip", "here", "ok", "why", "score")} | {"load": r["data"]} for r in rows],
            "t3_links": links}))
        return
    if len(rows) == 1:
        print(f"only this machine ({me}). The owner lists more with: box friends boxes \"NAME=IP NAME=IP\"")
    for r in rows:
        d = r["data"] or {}
        tag = " (here)" if r["here"] else ""
        if not d:
            print(f"  {r['name']:<14} {r['ip']:<16} down: {r['why']}")
            continue
        c = d.get("checks") if isinstance(d.get("checks"), dict) else None
        cq = (f"checks {c.get('holding', 0)}/{c['slots']}" + (f" +{c['waiting']} waiting" if c.get("waiting") else "")
              + "  ") if c and c.get("slots") else ""
        print(f"  {r['name'] + tag:<20} {d.get('ncpu', '?')} cpus  load {d.get('load1', '?'):<5} "
              f"{d.get('level', ''):<9} mem {d.get('mem', '?')}%  disk free {d.get('disk_free', '?')}%  "
              + (f"agents {d['agents']}  " if isinstance(d.get("agents"), int) else "")
              + ("someone is using it  " if d.get("person") is True else "")
              + ("maintenance: gets no new work  " if d.get("maintenance") is True else "")
              + f"{link_kind(d)}  " + (f"{d['reply_ms']} ms  " if "reply_ms" in d else "")
              + f"{cq}room {r['score']}" + (f"  ({r['why']})" if r["why"] else ""))
    print(f"best place for heavy work now: {best}" + (" (here)" if best == me else
                                                      "  ->  box run --anywhere -- CMD"))
    for peer, v in links.items():
        print(sblinkfix.line(peer, v, ago) + (f" Last error: {v['why']}" if v.get("why") else ""))


# ---------- sync + run ----------

def project_root(cwd):
    try:
        r = subprocess.run(["git", "-C", cwd, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                           timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return r.stdout.strip(), True
    except (OSError, subprocess.TimeoutExpired):
        pass
    return cwd, False


def mirror_rel(host, root):
    """The mirror's path under the remote home: stable per (box, folder) so syncs are incremental."""
    base = re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(root.rstrip("/")) or "root")[:40]
    h = hashlib.sha1(f"{host}:{os.path.realpath(root)}".encode()).hexdigest()[:10]
    return f".sharedbox/mirror/{base}-{h}"


def rsync_argv(root, is_git, dest, rel, with_git=False):
    """rsync the project to dest:~/rel. Git projects: .gitignore files are the filter (dir-merge, so nested ones
    count) and --delete removes what was deleted here; ignored things on the far side (its node_modules, build
    outputs) are excluded and so never deleted. -z: the machines may talk over Wi-Fi. --modify-window=-1: times to the
    nanosecond; by default a file saved again in the same second at the same size counts as unchanged."""
    argv = ["rsync", "-az", "--modify-window=-1", "--delete", "--mkpath", "-e", shlex.join(["ssh", *SSH_OPTS])]
    if is_git:
        argv += ["--filter=:- .gitignore"]
        if not with_git:
            argv += ["--exclude=/.git"]
    else:
        argv += [f"--exclude={x}" for x in NONGIT_EXCLUDES]
    return argv + [root.rstrip("/") + "/", f"{dest}:{rel}/"]


def prep_key(root, prep):
    h = hashlib.sha1(prep.encode())
    for name in LOCKFILES:
        try:
            with open(os.path.join(root, name), "rb") as f:
                h.update(name.encode() + b"\0" + hashlib.sha1(f.read()).digest())
        except OSError:
            pass
    return h.hexdigest()[:16]


# Sent with the command so an upgraded client also supervises jobs on older
# NixOS peers. Popen returns only once the new session exists. Killing a
# background setsid by group number before it ran used to miss the job.
_REMOTE_WATCH = """
import contextlib, os, select, signal, subprocess, sys
notice, wake = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
signal.set_wakeup_fd(wake)
for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
    signal.signal(sig, lambda *_: None)
events = select.poll()
events.register(notice, select.POLLIN)
events.register(0, select.POLLIN)

def closed(ready):
    return notice in ready or (0 in ready and not os.read(0, 4096))

if closed(dict(events.poll(0))):
    sys.exit(130)
fd = None
job = subprocess.Popen(["sh", "-c", sys.argv[1]], stdin=subprocess.DEVNULL, start_new_session=True)
try:
    fd = os.pidfd_open(job.pid)
    events.register(fd, select.POLLIN)
    while True:
        ready = dict(events.poll())
        if fd in ready:
            rc = job.wait()
            sys.exit(rc if rc >= 0 else 128 - rc)
        if closed(ready):
            sys.exit(130)
finally:
    if job.returncode is None:
        # Hold the leader unreaped until the final group signal, so its
        # number cannot be reused even if a descendant ignores TERM.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(job.pid, signal.SIGTERM)
            if fd is not None:
                select.select([fd], [], [], 2)
            os.killpg(job.pid, signal.SIGKILL)
        job.wait()
"""


def remote_script(rel, sub, cmd, env=None, prep="", key=""):
    """The sh script run on the other machine (in ~/rel/sub). Setup and CMD share a new process group
    with stdin from /dev/null. A watcher ends that group if the connection closes during startup,
    preparation or the command itself. The --prep stamp
    lives next to the mirror (~/rel.prep), not in it, so a sync's --delete doesn't wipe it."""
    q = shlex.quote
    envs = " ".join(f"{k}={q(str(v))}" for k, v in (env or {}).items())
    where = rel if sub in ("", ".") else f"{rel}/{sub}"
    # the stamp next to the mirror says when it was last used: the weekly clean removes mirrors unused for
    # MIRROR_KEEP_DAYS (lib/sbweekly.py mirror_targets)
    lines = [f"cd ~/{q(where)} || exit 97", f"touch ~/{q(rel)}.used 2>/dev/null"]
    if prep:
        lines += [f'if [ "$(cat ~/{q(rel)}.prep 2>/dev/null)" != {q(key)} ]; then',
                  f"  echo {q('box run: preparing (' + prep[:60] + ')')} >&2",
                  f"  sh -c {q(prep)} </dev/null || exit 98",
                  f"  echo {q(key)} > ~/{q(rel)}.prep",
                  "fi"]
    # Use the destination's normal check queue and memory group when available.
    lines += ['H=$(command -v heavy || true)',
              f"exec env SHAREDBOX_REMOTE=1 {envs} $H sh -c {q(shlex.join(cmd))}"]
    return "exec python3 -I -c " + q(_REMOTE_WATCH) + " " + q("\n".join(lines))


def run_local(cmd, why, box_bin):
    if why:
        print(f"box run: running here ({why})", file=sys.stderr, flush=True)
    if os.environ.get("TREEHOUSE_HEAVY_HERE") == "1":  # came from `heavy`: back to it, so it takes a slot here
        os.environ.pop("TREEHOUSE_CHECKQ", None)
        os.execvp(box_bin, [box_bin, "heavy", "--", *cmd])
    os.execvp(cmd[0], cmd)


def sync(root, is_git, dest, rel, with_git):
    t = time.time()
    try:
        r = subprocess.run(rsync_argv(root, is_git, dest, rel, with_git), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return f"sync failed: {ex}"
    if r.returncode != 0:
        return "sync failed: " + (r.stderr.strip().splitlines() or ["rsync error"])[-1][:200]
    print(f"box run: synced to {dest} in {time.time() - t:.1f}s", file=sys.stderr, flush=True)
    return ""


def fetch_back(dest, rel, root, paths):
    for p in paths:
        p = p.strip("/")
        if not p or ".." in p.split("/"):
            continue
        try:
            r = subprocess.run(["rsync", "-az", "-e", shlex.join(["ssh", *SSH_OPTS]), f"{dest}:{rel}/{p}",
                                os.path.join(root, os.path.dirname(p)) + "/"], stdin=subprocess.DEVNULL,
                               capture_output=True, text=True, timeout=1800)
            why = "" if r.returncode == 0 else (r.stderr.strip().splitlines() or [f"rsync exit {r.returncode}"])[-1]
        except (OSError, subprocess.TimeoutExpired) as ex:
            why = str(ex)
        if why:
            print(f"box run: couldn't copy back {p}: {why[:200]}", file=sys.stderr, flush=True)


def run_remote(dest, script, prefix=None):
    """Run script over ssh, streaming output (prefixed per line when sharding). Returns the exit code."""
    out = subprocess.PIPE if prefix else None
    p = subprocess.Popen(["ssh", *SSH_OPTS, dest, script], stdin=subprocess.PIPE, stdout=out,
                         stderr=subprocess.STDOUT if prefix else None)
    try:
        if prefix:
            for line in p.stdout:
                sys.stdout.write(f"[{prefix}] {line.decode(errors='replace')}")
                sys.stdout.flush()
        return p.wait()
    except KeyboardInterrupt:
        p.stdin.close()  # the remote watcher kills the job
        p.wait(10)
        return 130
    finally:
        if p.stdin and not p.stdin.closed:
            p.stdin.close()


def cmd_run(sb, cfg, user, home, a, box_bin):
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    a.shards = max(1, min(a.shards, 64))
    if not cmd:
        sys.exit("usage: box run [--anywhere|--on NAME] [--shards N] -- COMMAND...")
    if os.environ.get("SHAREDBOX_REMOTE") == "1":  # already on the far side: no ping-pong
        run_local(cmd, "", box_bin)
    if not sb.boxes(cfg):
        run_local(cmd, "no other machines listed", box_bin)
    rows, me = survey(sb, cfg, user, home)
    if a.on:
        r = next((r for r in rows if r["name"] == a.on), None)
        if not r:
            sys.exit(f"box run: no box called {a.on}; see box boxes")
        if not r["ok"] and not r["here"]:
            run_local(cmd, f"{a.on}: {r['why']}", box_bin)
        plan = [(i, a.on) for i in range(a.shards)] if a.shards > 1 else [(0, a.on)]
    elif a.shards > 1:
        plan = plan_shards(a.shards, rows, me)
    else:
        plan = [(0, pick(rows, me))]
    if all(b == me for _, b in plan) and a.shards <= 1:
        here = next(r for r in rows if r["here"])
        run_local(cmd, f"{me} has the most room ({here['score']})", box_bin)
    root, is_git = project_root(os.getcwd())
    sub = os.path.relpath(os.getcwd(), root)
    by_name = {r["name"]: r for r in rows}
    ready = {}
    for name in sorted({b for _, b in plan if b != me}):  # sync once per box, before any shard starts
        dest = by_name[name]["dest"]
        rel = mirror_rel(socket.gethostname(), root)
        err = sync(root, is_git, dest, rel, a.git)
        ready[name] = (dest, rel) if not err else None
        if err:
            print(f"box run: {name}: {err}; its shards run here", file=sys.stderr, flush=True)
    if a.prep == "auto":
        a.prep = auto_prep(root)
    key = prep_key(root, a.prep) if a.prep else ""

    def one(i, name, prefix):
        env = {"BOX_SHARD": i, "BOX_SHARDS": len(plan)} if len(plan) > 1 else {}
        if name == me or not ready.get(name):
            e = {**os.environ, "SHAREDBOX_REMOTE": "1", **{k: str(v) for k, v in env.items()}}
            p = subprocess.Popen([box_bin, "heavy", "--", *cmd], env=e, stdin=subprocess.DEVNULL,
                                 stdout=subprocess.PIPE if prefix else None,
                                 stderr=subprocess.STDOUT if prefix else None)
            if prefix:
                for line in p.stdout:
                    sys.stdout.write(f"[{prefix}] {line.decode(errors='replace')}")
                    sys.stdout.flush()
            return p.wait()
        dest, rel = ready[name]
        rc = run_remote(dest, remote_script(rel, sub, cmd, env, a.prep, key), prefix)
        if rc in (97, 98):
            print(f"box run: {name}: " + ("project folder missing there" if rc == 97 else "--prep failed"),
                  file=sys.stderr, flush=True)
        return rc

    if len(plan) == 1:
        i, name = plan[0]
        if not ready.get(name):
            run_local(cmd, f"couldn't copy the project to {name}", box_bin)
        print(f"box run: running on {name}", file=sys.stderr, flush=True)
        rc = one(i, name, None)
        if a.back and ready.get(name):
            fetch_back(*ready[name], root, a.back)
        sys.exit(rc)
    print("box run: shards " + ", ".join(f"{i}->{b}" for i, b in plan), file=sys.stderr, flush=True)
    rcs = [0] * len(plan)

    def worker(k, i, name):
        rcs[k] = one(i, name, f"{name}#{i}")
    ts = [threading.Thread(target=worker, args=(k, i, b)) for k, (i, b) in enumerate(plan)]
    for t in ts:
        t.start()
    try:
        for t in ts:
            t.join()
    except KeyboardInterrupt:
        sys.exit(130)
    for name, v in ready.items():
        if v and a.back:
            fetch_back(*v, root, a.back)
    bad = [f"#{plan[k][0]} on {plan[k][1]}: exit {rc}" for k, rc in enumerate(rcs) if rc]
    print("box run: all shards passed" if not bad else "box run: failed shards: " + "; ".join(bad),
          file=sys.stderr, flush=True)
    sys.exit(next((rc for rc in rcs if rc), 0))


# ---------- your account on the other boxes (federation: lib/sbfed.py) ----------

LOGIN_KEYS = ("claude", "codex", "gh")


def remote_json(dest, cmd, stdin_text=None, timeout=120):
    try:
        r = subprocess.run(["ssh", *SSH_OPTS, dest, cmd], input=stdin_text, capture_output=True, text=True,
                           timeout=timeout)
        return json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return {"ok": False, "error": "no answer from that machine (try box boxes)"}


def login_text(name, key, out):
    """What the agent tells the human after starting a login on another machine."""
    if out.get("done"):
        return f"{key}: already logged in on {name}."
    if not out.get("ok"):
        return f"{key} on {name}: {out.get('error', 'failed')}"
    lines = [f"Ask the human to open this link and approve the {key} login for the machine {name}:", "", f"  {out['url']}"]
    if out.get("code"):
        lines += ["", f"and type this code there: {out['code']}", "",
                  f"Then run: box boxes login {key} --on {name} --wait"]
    elif out.get("paste"):
        lines += ["", "It shows a code at the end. Get it from the human, then run:",
                  f"  box boxes login {key} --on {name} --code THE_CODE"]
    return "\n".join(lines)


def cmd_boxes_login(sb, cfg, user, home, a):
    if a.key not in LOGIN_KEYS or not a.on:
        sys.exit("usage: box boxes login claude|codex|gh --on BOX [--code X | --wait]")
    boxes = sb.boxes(cfg)
    if a.on not in boxes:
        sys.exit(f"no box called {a.on}; see box boxes")
    dest = ssh_dest(a.on, boxes[a.on], user, home)
    if a.code:
        out = remote_json(dest, f"box _portal login-code {a.key}", stdin_text=a.code)
    elif a.wait:
        deadline = time.time() + 180
        out = {}
        while time.time() < deadline:
            out = remote_json(dest, f"box _portal login-check {a.key}")
            if out.get("done"):
                break
            time.sleep(3)
    else:
        out = remote_json(dest, f"box _portal login-start {a.key}", timeout=90)
        print(login_text(a.on, a.key, out))
        sys.exit(0 if out.get("ok") else 1)
    print(f"{a.key} on {a.on}: " + ("logged in" if out.get("done") else out.get("error", "not yet")))
    sys.exit(0 if out.get("done") else 1)


def cmd_boxes_setup(sb, cfg, user, home, box_bin):
    """The link pass the root timer runs every 12 h, now: T3 links both ways, GitHub, git identity."""
    boxes = sb.boxes(cfg)
    me = next((n for n, ip in boxes.items() if ip == sb.tailscale_ip4()), socket.gethostname().split(".")[0])
    peers = {n: ip for n, ip in boxes.items() if n != me}
    if not peers:
        sys.exit("only this machine; nothing to connect")
    rec = (sb.registry().get("users") or {}).get(user) or {}
    req = json.dumps({"peers": peers, "self": me, "home": (rec.get("home_box") or me) == me})
    r = subprocess.run([box_bin, "_fed-user", "link"], input=req, capture_output=True, text=True, timeout=900)
    try:
        notes = json.loads(r.stdout.strip().splitlines()[-1]).get("notes") or []
    except (ValueError, IndexError):
        notes = [r.stderr.strip()[-300:] or "failed"]
    for n in notes:
        print(n)
    st = sb.read_json(os.path.join(home, ".sharedbox", "boxes-state.json"), {}) or {}
    for name, p in (st.get("peers") or {}).items():
        if not p.get("ssh"):
            print(f"{name}: your account isn't there yet (copied from the primary within ~5 minutes of joining)")
            continue
        print(f"{name}: ssh ok, T3 {'linked' if p.get('t3') else 'not linked yet'}")
        for k in p.get("missing_logins") or []:
            print(f"  {k} isn't logged in there yet: box boxes login {k} --on {name}")


JOIN_OPS = ("add", "joining", "cancel", "remove", "check", "follow", "owner-ssh", "join")     # sbboxmachines.machines_join


def add_parsers(s, sb, cfg, user, home, box_bin, main_fn=None, roles_fn=None, record_fn=None, join_fn=None):
    """The argparse hook lib/box calls: `box boxes` and `box run`. main_fn: `box machines main NAME` (the owner moves
    the main role); roles_fn: the owner account's line about which machine is the main one, after the status."""
    x = s.add_parser("boxes", aliases=["machines"],
                     help="load on each linked machine and the best place for heavy work (also: box machines; "
                          "owner: add NAME links a new machine, remove NAME, joining, check; main NAME makes NAME the main machine)")
    x.add_argument("op", nargs="?", default="status", choices=["status", "setup", "login", "main", "record", *JOIN_OPS])
    x.add_argument("key", nargs="?", help="login: claude | codex | gh; main: the machine; record: a machine (box record); "
                                          "add, joining, cancel, remove, check, follow, owner-ssh: the machine")
    x.add_argument("state", nargs="?", help="owner-ssh: on | off")
    x.add_argument("--hours", type=float, help="add: how long the code works (4; at most 72)")
    x.add_argument("--replace", action="store_true", help="add: a machine of that name is linked already and was set up anew")
    x.add_argument("--owner-ssh", action="store_true", help="add: your own account may sign in from it on the other machines")
    x.add_argument("--follow", action="store_true", help="add, joining NAME: say each step until it has joined")
    x.add_argument("--yes", action="store_true", help="main: only after the person said yes")
    x.add_argument("--force", action="store_true", help="main: even if the two machines run different versions; with main NAME --abandon: the new machine "
                        "is gone for good (it is still asked; if it took over, this machine steps down then)")
    x.add_argument("--abandon", action="store_true",
                   help="main: give up a hand-over whose new machine is gone for good (refused if it may have taken over)")
    x.add_argument("--on", metavar="NAME", help="login: which machine")
    x.add_argument("--code", help="login: the code the browser showed (Claude)")
    x.add_argument("--wait", action="store_true", help="login: wait for a device login to finish")
    x.add_argument("--json", action="store_true")

    def boxes_fn(a):
        if a.op == "login":
            return cmd_boxes_login(sb, cfg, user, home, a)
        if a.op == "setup":
            return cmd_boxes_setup(sb, cfg, user, home, box_bin)
        if a.op == "main":
            return main_fn(a) if main_fn else sys.exit("box machines main: not available here")
        if a.op in JOIN_OPS:
            return join_fn(a) if join_fn else sys.exit(f"box machines {a.op}: not available here")
        if a.op == "record":  # = box record NAME
            a.name = a.key
            return record_fn(a) if record_fn else sys.exit("box machines record: not available here")
        cmd_boxes(sb, cfg, user, home, a.json)
        if roles_fn and not a.json:
            roles_fn(a)
    x.set_defaults(fn=boxes_fn)
    x = s.add_parser("run", help="run a heavy command on the least busy machine (falls back to here)")
    g = x.add_mutually_exclusive_group()
    g.add_argument("--anywhere", action="store_true", help="the default: pick the machine with the most room")
    g.add_argument("--on", metavar="NAME", help="this machine by name")
    x.add_argument("--shards", type=int, default=1, help="split into N runs (env BOX_SHARD/BOX_SHARDS)")
    x.add_argument("--prep", default="auto", help="setup run there only when lockfiles change (default auto: the "
                   "lockfile's install, e.g. pnpm install / npm ci / uv sync; '' for none)")
    x.add_argument("--back", action="append", default=[], help="path to copy back afterwards (repeatable)")
    x.add_argument("--git", action="store_true", help="also sync .git (for commands that need history)")
    x.add_argument("cmd", nargs="...")
    x.set_defaults(fn=lambda a: cmd_run(sb, cfg, user, home, a, box_bin))
