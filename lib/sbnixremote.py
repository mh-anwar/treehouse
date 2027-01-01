"""Nix builds run on whichever linked machine has room (docs/nixos.md, "Nix builds on the other machines").

Agents type `nix build` / `nix flake check` as always. The Nix daemon asks a build hook, once per derivation, whether
another machine should build it; treehouse's hook (lib/sharedbox-nix-hook) answers with a look at every machine's load
at that moment, then hands the build to Nix's own remote builder. Nothing runs in the background for this.

Two halves:
- Trust, set up by root's fed-sync from the signed rosters (lib/sbfed.py): each machine has a root-only SSH key for
  this and publishes its public half; the others accept it for one account (`treehouse-nix`), only from that machine's
  Tailscale address, and only to run `nix-daemon --stdio` (nix/parts/builders.nix). Friends never see the key and get no
  shell, no login and no setting that points their builds at a machine: they talk to their own machine's daemon, and
  it decides. As in any Nix setup with remote builders, root on one machine can put store paths on the others.
- The decision (choose): only sandboxed builds without network move. Builds that fetch something (fixed-output) have
  the network of the machine they run on, so they stay on the machine of the person who asked for them.
Stdlib only.
"""

import base64
import hashlib
import json
import math
import os
import re
import time

import sbfed

KEY = os.path.join(sbfed.FED_ETC, "nix_ed25519")      # root 0600: this machine's key for building on the others
MARKER = "/etc/treehouse/nix-remote.json"             # written by nix/parts/builders.nix
DIR = "/var/lib/treehouse/nix"                        # root 0755: authorized_keys (sshd), peers.json (the hook)
RUN = "/run/treehouse"
ACCOUNT = "treehouse-nix"
BUILDERS = "@/etc/treehouse/nix-builders"             # nix.conf's `builders` while treehouse decides (no such file)
FEATURE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,40}")
SYSTEM_RE = re.compile(r"[a-z0-9_]{1,20}-[a-z0-9]{1,20}")

SMALL_ROOM = 2.0              # free cores this machine needs to keep glue builds without asking anyone
BUILD_FAILED = re.compile(rb"build of .{0,300} on .{0,200} failed: ")   # Nix: the build failed, not the connection
BEAT, MIN_MORE = 1.5, 1.0     # as sbmulti.pick: another machine must have clearly more room
LOAD_LAG_S = 60.0             # a build just handed out isn't in the machine's 1-minute load yet
FULL = 1.0                    # only small glue builds may cross Wi-Fi when the local machine is full
LOST_S = 600                  # a machine that vanished during a build isn't asked again for this long


# ---------- trust (root, from fed-sync) ----------

def offer(marker=MARKER, key=KEY):
    """This machine's roster field ({"key", "system", "features"}), or None when the add-on's part is off."""
    m = read_json(marker)
    if not isinstance(m, dict):
        return None
    try:
        with open(key + ".pub") as f:
            pub = f.read()
    except OSError:
        return None
    feats = [x for x in m.get("features") or [] if x != "kvm" or os.path.exists("/dev/kvm")]
    return clean_offer({"key": pub, "system": m.get("system"), "features": feats, "wifi": on_wifi(),
                        "localBuild": m.get("localBuild")})


def on_wifi(routes="/proc/net/route", net="/sys/class/net"):
    """Whether this machine reaches the others over Wi-Fi. A VM test's inputs and disk images are gigabytes: over Wi-Fi
    the copying takes longer than the build, and several at once stall the link until SSH gives the machine up."""
    import sbmulti
    return sbmulti.local_link(routes, net)["kind"] == "wifi"


def clean_offer(d):
    """A roster's "nix" field with every part checked, or None."""
    if not isinstance(d, dict):
        return None
    key = sbfed.clean_key(d.get("key"))
    system = str(d.get("system") or "")
    if not key or not SYSTEM_RE.fullmatch(system):
        return None
    feats = d.get("features")
    feats = [f for f in feats if isinstance(f, str) and FEATURE_RE.fullmatch(f)] if isinstance(feats, list) else []
    out = {"key": sbfed.key_id(key), "system": system, "features": sorted(set(feats))[:20]}
    if d.get("localBuild") is True:
        out["localBuild"] = True
    return dict(out, wifi=True) if d.get("wifi") is True else out


def peers_from(boxes, me, docs, now):
    """{machine: {"ip", "key", "host_key", "system", "features"}} from the other machines' signed rosters. A machine
    not in BOXES any more, silent for KEEP_KEYS_DAYS or without a pinned host key isn't one."""
    out = {}
    for name, ip in boxes.items():
        doc = docs.get(name)
        if name == me or not isinstance(doc, dict) or now - int(doc.get("ts") or 0) > sbfed.KEEP_KEYS_DAYS * 86400:
            continue
        o, host = clean_offer(doc.get("nix")), sbfed.clean_key(doc.get("host_key"))
        if o and host:
            out[name] = dict(o, ip=ip, host_key=sbfed.key_id(host))
    return out


def authorized_keys(peers):
    """Only from that machine's own Tailscale address; `restrict`: no terminal, no forwarding. sshd's ForceCommand
    (builders.nix) decides what runs, whatever the client asks for."""
    return "".join(f'from="{p["ip"]}",restrict {p["key"]} {name}\n' for name, p in sorted(peers.items()))


def apply_peers(me, peers, dirpath=DIR):
    """Write what sshd and the hook read. Returns True when something changed."""
    changed = False
    for name, text in (("authorized_keys", authorized_keys(peers)),
                       ("peers.json", json.dumps({"me": me, "peers": peers}, indent=1, sort_keys=True) + "\n")):
        path = os.path.join(dirpath, name)
        try:
            with open(path) as f:
                if f.read() == text:
                    continue
        except OSError:
            pass
        sbfed.write_private(path, text, mode=0o644)   # public keys and addresses only
        changed = True
    return changed


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


# ---------- what a derivation is ----------

OUTPUTS = re.compile(r'Derive\(\[((?:\("[^"]*","[^"]*","[^"]*","[^"]*"\),?)+)\]')


def build_targets(text, here, peers):
    """Only send uphill in a fixed ordering for these store outputs, including on retry.

    The daemon locks its outputs before it asks the hook. Two independent invocations can therefore
    block each other even if incoming work always builds locally. Neither load, peer availability nor
    the .drv path (which Nix can rewrite on transfer) may influence the ordering. Rotate it per output
    so both directions stay useful. During upgrades skip peers without the local-only receiver.
    """
    match = OUTPUTS.match(text)
    paths = re.findall(r'\("[^"]*","([^"]*)","[^"]*","[^"]*"\)', match[1]) if match else []
    if not here or not paths or not all(paths):
        return {}

    output = min(paths)

    def rank(name):
        return hashlib.sha256(f"{output}:{name}".encode()).digest()

    mine = rank(here)
    return {n: p for n, p in peers.items() if p.get("localBuild") is True and rank(n) > mine}


def drv_job(text, features=()):
    """What moving this derivation takes, from the text of its .drv: None when it must stay on this machine, else
    {"cores": how many it will keep busy, "small": True for glue (config files, wrappers) that is done sooner here}."""
    m = OUTPUTS.match(text)
    if not m:
        return None    # a format this doesn't know (a dynamic or versioned derivation)
    # ("out","/nix/store/...","sha256","<hash>"): fixed-output builds have network access; content-addressed and
    # impure ones name a hash type without a hash
    if any(algo or digest for algo, digest in re.findall(r'\("[^"]*","[^"]*","([^"]*)","([^"]*)"\)', m.group(1))):
        return None
    if '("__noChroot","1")' in text or r'\"__noChroot\":true' in text:
        return None
    feats = set(features)
    if feats & {"nixos-test", "kvm"}:
        return {"cores": 4, "small": False}
    if "big-parallel" in feats:
        return {"cores": 8, "small": False}
    if ('("buildCommand",' in text or r'\"buildCommand\":' in text) and not \
            ('("src",' in text or r'\"src\":' in text):
        return {"cores": 1, "small": True}
    return {"cores": 4, "small": False}


# ---------- which machine ----------

def defer_remote_build(psi_io):
    """An incoming build can trigger store cleanup while local work is already waiting on I/O."""
    import sbcommon as sb
    if type(psi_io) not in (int, float) or not sb.PRESSURE["psi_io"][0] < psi_io <= 100:
        return False
    marker = read_json(MARKER)
    floor = marker.get("minFree") if isinstance(marker, dict) else None
    if isinstance(floor, str) and re.fullmatch(r"[0-9]{1,20}", floor):
        floor = int(floor)
    if type(floor) is not int or floor <= 0:
        return False
    try:
        total, free = sb.disk_free("/nix/store")  # /home may have plenty of space on a different disk
    except OSError:
        return False
    return total > 0 and 0 <= free <= total and free < floor


def reserved(jobs, name, now):
    """Cores of builds handed to `name` a moment ago that its load average doesn't show yet."""
    return sum(j["cores"] * math.exp(-(now - j["t"]) / LOAD_LAG_S) for j in jobs
               if j.get("m") == name and now >= j["t"])


def choose(job, here, rooms, peers, jobs, now, system, features, lost=(), wifi=False):
    """The machine to build on, or None for here. here: this machine's name; rooms: {machine: free cores}
    (sbmulti.score; this machine included, one that didn't answer missing); jobs: recent hand-outs from here; wifi: this machine is on Wi-Fi."""
    room = {n: r - reserved(jobs, n, now) for n, r in rooms.items()}
    mine = max(0.0, room.get(here, 0.0))
    if job is None or (job["small"] and mine >= SMALL_ROOM):
        return None
    ok = [n for n, p in peers.items() if room.get(n, 0) > 0 and n not in lost and p["system"] == system
          and set(features) <= set(p["features"]) and (job["small"] and mine < FULL or not (wifi or p.get("wifi")))]
    best = min(ok, key=lambda n: (bool(peers[n].get("wifi")), -room[n], n), default=None)
    if best is not None and room[best] >= mine * BEAT and room[best] - mine >= MIN_MORE:
        return best
    return None


def builder_line(p, key=KEY):
    """One line of Nix's `builders` setting. 64 slots: how much a machine takes is decided by choose, not counted."""
    host = base64.b64encode(p["host_key"].encode()).decode()
    return (f"ssh-ng://{ACCOUNT}@{p['ip']} {p['system']} {key} 64 1 "
            f"{','.join(p['features']) or '-'} - {host}")


class Jobs:
    """This machine's recent hand-outs, shared by every running hook (a file under a lock)."""

    def __init__(self, path=os.path.join(RUN, "nix-jobs.json")):
        self.path = path

    def update(self, fn):
        """fn(state) under the lock; state: {"jobs": [{m, cores, t, pid}], "lost": {machine: ts},
        "dropped": ts}. Returns fn's result."""
        import sbcommon as sb
        with sb.file_lock(self.path + ".lock", wait=10):
            now = time.time()
            st = read_json(self.path, {}) or {}
            st = {"jobs": [j for j in st.get("jobs") or [] if now - j["t"] < 5 * LOAD_LAG_S],
                  "lost": {m: t for m, t in (st.get("lost") or {}).items() if now - t < LOST_S},
                  "dropped": st.get("dropped") or 0}    # when a build last ended for want of any machine (route shim)
            out = fn(st)
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f)
            os.chmod(tmp, 0o644)
            os.replace(tmp, self.path)
            return out


# ---------- the build hook's wire format (Nix's worker protocol: little-endian 64-bit numbers, padded strings) ----------

def num(n):
    return int(n).to_bytes(8, "little")


def string(s):
    b = s if isinstance(s, bytes) else s.encode()
    return num(len(b)) + b + b"\0" * (-len(b) % 8)


class Wire:
    """Reads the daemon's messages, keeping the raw bytes so they can be replayed to Nix's own hook."""

    def __init__(self, read):
        self.read, self.raw = read, bytearray()

    def exact(self, n):
        out = bytearray()
        while len(out) < n:
            b = self.read(n - len(out))
            if not b:
                raise EOFError
            out += b
        self.raw += out
        return bytes(out)

    def num(self):
        return int.from_bytes(self.exact(8), "little")

    def string(self):
        n = self.num()
        if n > 64 << 20:
            raise ValueError("string too long")
        s = self.exact(n)
        self.exact(-n % 8)
        return s.decode("utf-8", "surrogateescape")

    def strings(self):
        return [self.string() for _ in range(self.num())]

    def take(self):
        raw, self.raw = bytes(self.raw), bytearray()
        return raw
