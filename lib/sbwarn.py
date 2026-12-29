"""Early warnings: things that fail without anybody noticing, found while there is still time.

sharedbox-health's hourly check asks `warnings` and gets [(level, text)] like its own alerts; lib/sbproblems.py knows the
texts by how they begin (KINDS) and hands each to an agent, or to the owner when only a person can do it (PERSON).
What is looked at, always a value some program states, never words in a log:
  - this machine's Tailscale sign-in: when it runs out, or that it has (Tailscale's own local API);
  - the declared data drives (/etc/treehouse/machine.json, written by nix/parts/machine.nix): mounted, and not full;
  - a passphrase that somebody has to type at every start, on a machine that restarts by itself;
  - programs that have been waiting for a drive for STUCK_S without a break (`stuck_step`, every few minutes);
  - programs stopped again and again because the memory ran out (telemetry's events, `KILL_HOURS`);
  - T3 Connect, set up but not reachable (T3's own check, run by the account's T3 tick).

What a person turned off is never reported: a Tailscale that was signed out or stopped on purpose, a machine under
planned maintenance. Each text says what happens if nobody acts, and has no number that changes by the hour in it, so one
problem stays one problem.

Stdlib only; everything takes its inputs explicitly, so it's unit-testable.
"""

import calendar
import json
import os
import pwd
import socket
import time

import sbreserve
from sbproblems import MACHINES_PAGE

FACTS = "/etc/treehouse/machine.json"
TAILSCALE_SOCKET = "/run/tailscale/tailscaled.sock"
TAILSCALE_OWN = ("", "https://controlplane.tailscale.com", "https://login.tailscale.com")   # else: a server of their own
EXPIRY_SOON = 21 * 86400
EXPIRY_NOW = 3 * 86400      # said once more, as something that can't wait
DRIVE_FULL_PCT, DRIVE_FULL_BYTES = 5, 50 << 30   # both: 5% of a big drive is still a lot of room
STUCK_S = 600
STUCK_EVERY = 300
KILL_HOURS = 3              # memory ran out in this many different hours of the last day: not one bad test run
CONNECT_S = 3600


# ---------- Tailscale ----------

def tailscale_api(what, method="GET", path=None):
    """tailscaled's local API (what the `tailscale` command uses): the answer as a dict, {} when it doesn't answer."""
    import http.client   # here: the sample that runs every minute doesn't need it
    con = http.client.HTTPConnection("local-tailscaled.sock", timeout=10)
    try:
        con.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        con.sock.settimeout(10)
        con.sock.connect(path or TAILSCALE_SOCKET)
        con.request(method, "/localapi/v0/" + what)
        r = con.getresponse()
        body = r.read(4 << 20)
        d = json.loads(body) if r.status == 200 and body.strip() else {}
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError, http.client.HTTPException):
        return {}
    finally:
        con.close()


def when(text):
    """'2027-01-05T02:52:30Z' -> epoch, 0 for none."""
    try:
        return calendar.timegm(time.strptime(str(text)[:19], "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


def signed_out(status, prefs):
    """It is meant to be on, and needs a new sign-in: the sign-in ran out, or was taken back. Somebody who signs out or
    switches Tailscale off changes what is meant to be (WantRunning), and a machine that never signed in isn't on."""
    return status.get("BackendState") in ("NeedsLogin", "NeedsMachineAuth") and prefs.get("WantRunning") is True


def sign_in_link(api=tailscale_api, tries=5, wait=time.sleep):
    """The link a person opens to sign this machine in again. Asking for one changes nothing on the machine or in its
    settings; it is what `tailscale up` does before it waits. "" when there is none (or nothing to sign in to)."""
    st, prefs = api("status?peers=false"), api("prefs")
    if not signed_out(st, prefs):
        return ""
    if not st.get("AuthURL"):
        api("login-interactive", "POST")
        for _ in range(tries):
            wait(1)
            st = api("status?peers=false")
            if st.get("AuthURL"):
                break
    url = str(st.get("AuthURL") or "")
    return url if url.startswith(("https://", "http://")) and url.isprintable() and " " not in url and len(url) < 300 else ""


def own_server(prefs):
    """Signed in to a control server of their own: Tailscale's website doesn't know these machines."""
    return str(prefs.get("ControlURL") or "").rstrip("/") not in TAILSCALE_OWN


def tailscale_problems(status, prefs, now, link=""):
    if signed_out(status, prefs):
        return [("red", "this machine is signed out of Tailscale, and needs a person: until somebody signs it in again, "
                        "nobody reaches it from outside its own network (T3, the dashboard, SSH, the other machines)."
                 + (f" Open {link} and sign in" if link else ""))]
    ends = when((status.get("Self") or {}).get("KeyExpiry") or "")
    if status.get("BackendState") != "Running" or not ends or ends - now > EXPIRY_SOON:
        return []
    day = time.strftime("%Y-%m-%d", time.localtime(ends))
    todo = ("Turn its key expiry off on your own Tailscale server" if own_server(prefs) else
            f"Open {MACHINES_PAGE}, click the three dots next to this machine, then Disable key expiry")
    soon = "in a few days and needs a person" if ends - now <= EXPIRY_NOW else "soon"
    return [("red", f"this machine's Tailscale sign-in runs out {soon} ({day}): then nobody reaches it from outside its own "
                    f"network (T3, the dashboard, SSH, the other machines). {todo}")]


# ---------- data drives ----------

def drive_problems(facts, table, now_files=None, space=sbreserve.free_total, there=os.path.exists, root_dev=None):
    """Declared drives that aren't mounted, and drives of the configuration that fill up. table: sbreserve.mounts."""
    out = []
    for d in facts.get("dataDisks") or []:
        point, uuid = str(d.get("mountPoint") or ""), str(d.get("uuid") or "")
        if not point or any(m[0] == point for m in table):
            continue
        try:
            files = len(os.listdir(point)) if now_files is None else now_files(point)
        except OSError:
            files = 0
        out.append(("red", f"the drive for {point} isn't mounted "
                           + ("(it is plugged in)" if there(f"/dev/disk/by-uuid/{uuid}") else "(it isn't found: unplugged or broken)")
                           + f": what programs save in {point} lands on the main disk instead"
                           + (", and some already has" if files else "")
                           + ". If nobody acts, the main disk fills up and the files end up in two places"))
    for point in facts.get("drives") or []:
        m = sbreserve.mount_of(point, table)
        if not m or m[0] != point or "ro" in m[4] or m[3] == root_dev:
            continue
        try:
            free, total = space(point)
        except OSError:
            continue
        if total and 100 * free / total < DRIVE_FULL_PCT and free < DRIVE_FULL_BYTES:
            out.append(("red", f"the drive at {point} is almost full (less than {DRIVE_FULL_PCT}% free). When it is full, "
                               "programs that save there stop, backups too if they go there"))
    return out


def drive_trouble(state):
    """Drives that sharedbox-janitor's hourly look (lib/sbdrives.py) found something wrong with, besides what SMART's own
    verdict says (sharedbox-health reports that)."""
    out = []
    for d in state.get("drives") or []:
        why = [w for w in d.get("why") or [] if "failing" not in w]
        if d.get("trouble") and why:
            out.append(("red", f"the drive {d.get('model') or d.get('name')} has trouble: {'; '.join(why)}. If nobody acts, what "
                               "is on it may be lost"))
    return out


# ---------- a passphrase at start ----------

def unlocks_itself(dev):
    """Does this LUKS drive have a way in besides a passphrase (a key in the computer's security chip, a network key)?
    Read from the header (LUKS2 keeps its "tokens" there as JSON). False when it can't be read or has none."""
    try:
        with open(dev, "rb") as f:
            head = f.read(4096)
            if head[:6] != b"LUKS\xba\xbe" or int.from_bytes(head[6:8], "big") != 2:
                return False
            body = f.read(min(int.from_bytes(head[8:16], "big"), 16 << 20) - 4096)
        tokens = json.loads(body.split(b"\0", 1)[0]).get("tokens") or {}
    except (OSError, ValueError, AttributeError):
        return False
    return any(isinstance(t, dict) and t.get("type") in ("systemd-tpm2", "clevis") and not t.get("tpm2-pin")
               for t in tokens.values())


def passphrase_problems(facts, cfg, itself=unlocks_itself):
    asks = [d for d in facts.get("asksAtStart") or [] if not itself(str(d.get("device") or ""))]
    days = str(cfg.get("SCHEDULED_REBOOT_DAYS") or "").strip()
    updates = str(cfg.get("UPDATE_REBOOT") or "").strip().lower() == "night"
    if not asks or not (days or updates):
        return []
    why = " and ".join(([f"every {days.replace(',', ', ')}"] if days else []) + (["after updates"] if updates else []))
    return [("red", "somebody has to type a passphrase at every start of this machine, and it restarts by itself at "
                    f"{cfg.get('REBOOT_TIME') or '04:00'} ({why}): after such a night it stays off until somebody types it")]


# ---------- programs that wait for a drive and never get an answer ----------

def waiting(proc="/proc"):
    """{"pid.start": [context switches, name, uid]} of every thread that waits for a device right now and can't be
    interrupted (state D). Not the kernel's own threads: some sleep that way for good."""
    out = {}
    for pid in filter(str.isdigit, os.listdir(proc)):
        try:
            tids = os.listdir(f"{proc}/{pid}/task")
        except OSError:
            continue
        for tid in tids:
            base = f"{proc}/{pid}/task/{tid}"
            try:
                with open(base + "/stat") as f:
                    head, _, rest = f.read().rpartition(")")
                rest = rest.split()
                if rest[0] != "D" or int(rest[6]) & 0x00200000:   # PF_KTHREAD
                    continue
                with open(base + "/wchan") as f:
                    if f.read().strip() == "wait_for_vfork_done":   # waits for its own child, not for a drive
                        continue
                with open(base + "/status") as f:
                    kv = dict(line.split(":", 1) for line in f if ":" in line)
                turns = int(kv["voluntary_ctxt_switches"]) + int(kv["nonvoluntary_ctxt_switches"])
                name = head.partition("(")[2]
                if name.startswith("/"):   # started by a path that was cut off: the program's file says more
                    name = os.path.basename(os.readlink(f"{proc}/{pid}/exe"))
                out[f"{tid}.{rest[19]}"] = [turns, name, int(kv["Uid"].split()[0])]
            except (OSError, ValueError, KeyError, IndexError):
                continue
    return out


def stuck_step(old, seen, now):
    """{thread: [context switches, name, uid, since]}: the same thread, waiting, and not once woken since the last look (its
    count of context switches would have moved): it has had no answer all that time. A busy one gets many a second."""
    out = {}
    for k, (turns, name, uid) in seen.items():
        was = old.get(k)
        same = isinstance(was, list) and len(was) == 4 and was[0] == turns
        out[k] = [turns, name, uid, was[3] if same else int(now)]
    return out


def user_name(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def stuck_problems(state, now):
    """state: {"ts", "threads"} as the sample leaves it."""
    if now - float(state.get("ts") or 0) > 3 * STUCK_EVERY:
        return []
    names = sorted({f"{t[1]} ({user_name(t[2])})" for t in (state.get("threads") or {}).values() if now - t[3] >= STUCK_S})
    if not names:
        return []
    return [("red", "programs have been stuck waiting for a drive that doesn't answer: " + ", ".join(names[:5])
             + ". They can't be stopped, whatever needs that drive stops too, and a restart may take long")]


# ---------- memory that runs out again and again ----------

def memory_problems(events):
    """events: [(ts, kind, user, detail)] of the last day from telemetry. A job that hit its own limit is that limit at
    work, not a machine without memory."""
    kills = [e for e in events if not (e[1] == "oom_kill" and str(e[3]).endswith(" (limit)"))]
    if len({int(e[0] // 3600) for e in kills}) < KILL_HOURS:
        return []
    names = {}
    for _, kind, user, detail in kills:
        what = (f"{detail} " if kind != "oomd_kill" and detail else "programs ") + (f"({user})" if user else "(the system)")
        names[what] = names.get(what, 0) + 1
    most = sorted(sorted(names, key=lambda w: (-names[w], w))[:4])
    return [("yellow", "the memory ran out again and again in the last day, and programs were stopped: " + ", ".join(most)
             + ". It goes on until what needs so much gets less to do or more memory")]


def memory_events(con, now):
    return con.execute("SELECT ts, kind, user, detail FROM events WHERE ts >= ? AND kind IN "
                       "('oom_kill', 'earlyoom_kill', 'oomd_kill')", (now - 86400,)).fetchall()


# ---------- T3 Connect ----------

def connect_answer(text):
    """`t3 connect status --json` -> {"ok", "cause"}, or None when this T3 isn't linked or says nothing usable."""
    try:
        d = json.loads(text)
        reach = d["reachability"]
        if d.get("linked") is not True or reach["status"] not in ("reachable", "unreachable"):
            return None
        return {"ok": reach["status"] == "reachable", "cause": str(reach.get("cause") or "")[:40]}
    except (ValueError, KeyError, TypeError):
        return None


def connect_problems(account, now):
    """account: the owner account's entry in t3.json. A T3 that sleeps isn't asked, so it has no answer there."""
    c = account.get("connect") if isinstance(account, dict) else None
    if not isinstance(c, dict) or c.get("ok") is not False or now - float(c.get("ts") or 0) > 3 * 3600 \
            or now - float(c.get("since") or now) < CONNECT_S:
        return []
    return [("yellow", f"T3 Connect is set up but doesn't reach this machine's T3 ({str(c.get('cause') or 'unknown')}): the T3 app "
                       "finds it over Tailscale only, not from anywhere else")]


# ---------- all of them (root, hourly) ----------

def facts(path=FACTS):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def warnings(sb, cfg, now, maintenance=False):
    """[(level, text)] of everything above. One that can't be looked at says nothing and never stops the others."""
    import sys

    def tailscale():
        st, prefs = tailscale_api("status?peers=false"), tailscale_api("prefs")
        return tailscale_problems(st, prefs, now, sign_in_link() if signed_out(st, prefs) else "")

    def drives():
        table = sbreserve.table()
        root = sbreserve.mount_of("/", table)
        return drive_problems(facts(), table, root_dev=root and root[3])

    def trouble():
        import sbdrives
        return drive_trouble(sb.read_json(sbdrives.STATE, {}) or {})

    def memory():
        import sbtelemetry
        path = os.path.join(sbtelemetry.telemetry_dir(sb.STATE_DIR), "telemetry.db")
        return memory_problems(sbtelemetry.read(path, lambda con: memory_events(con, now)) if os.path.exists(path) else [])

    def connect():
        own = sb.owner_account(cfg)
        return connect_problems(((sb.read_json(sb.T3_STATE, {}) or {}).get("accounts") or {}).get(own.pw_name if own else ""), now)

    out = []
    for look in ([] if maintenance else [tailscale, drives, trouble]) + [
            lambda: passphrase_problems(facts(), cfg), lambda: stuck_problems(sb.read_json(stuck_path(sb), {}) or {}, now),
            memory, connect]:
        try:
            out += look()
        except Exception as e:  # noqa: BLE001
            print(f"early warnings: {e!r}", file=sys.stderr)
    return out


def stuck_path(sb):
    return os.path.join(sb.STATE_DIR, "health", "stuck.json")


def stuck_sample(sb, now):
    """From the minute sample: one look every STUCK_EVERY."""
    path = stuck_path(sb)
    st = sb.read_json(path, {}) or {}
    if now - float(st.get("ts") or 0) < STUCK_EVERY - 30:
        return
    old = st.get("threads") if now - float(st.get("ts") or 0) <= 3 * STUCK_EVERY else {}
    sb.write_json(path, {"ts": int(now), "threads": stuck_step(old or {}, waiting(), now)}, mode=0o600)
