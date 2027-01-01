"""Permit and scheduling for an application group. The manager handles only names and capture times."""
import os
import pwd
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import sbcommon as sb
import sbfed
import sbsuccessor
import sbsuccessorsite as site
from sbsuccessorapp import manifest, FRESH, INTERVAL, KEYS

STATE = Path(sb.STATE_DIR) / "successor"
REPORT = STATE / "app.json"
PLAN = STATE / "app-plan.json"
RUN = Path("/run/sharedbox/successor-app")
GUARD = "sharedbox-app-guard.service"


def members():
    return list(manifest().get("members", {}))


def account(name, op, source, epoch):
    """SSH and application operations belong to the member, never the scheduler."""
    try:
        user = pwd.getpwnam(name)
        if not user.pw_uid:
            return 0
        result = subprocess.run([sys.executable, "-I", os.path.join(sb.LIB_DIR, "sbsuccessorapp.py"),
                                 op, source, str(epoch)], user=user.pw_uid, group=user.pw_gid,
                                extra_groups=os.getgrouplist(name, user.pw_gid), cwd="/",
                                env={"HOME": user.pw_dir, "USER": name, "PATH": "/run/current-system/sw/bin:/usr/bin:/bin"},
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=180 if op == "fetch" else 4, check=True)
        if op == "key":
            key = sbfed.clean_key(result.stdout.decode())
            return {"uid": user.pw_uid, "key": sbfed.key_id(key)} if key else None
        if op == "fetch":
            stamp, size, busy = map(int, result.stdout.split())
            return stamp, size, busy
        return int(result.stdout)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        return 0


def offer(cfg, me):
    if not members() or cfg.get("SUCCESSOR_MODE") not in ("active", "watch"):
        return None
    return {"app": manifest()["id"], "keys": {n: key for n in members() if (key := account(n, "key", me, 0))}}


def authorize(cfg, docs):
    """Called only with the linked peers' verified signed rosters. Never edit personal SSH files."""
    if not members() and not KEYS.exists():
        return
    KEYS.mkdir(mode=0o755, parents=True, exist_ok=True)
    KEYS.parent.chmod(0o755)
    KEYS.chmod(0o755)
    boxes = sb.boxes(cfg)
    peers = {p: d for p, d in docs.items() if p in boxes and sbfed.fresh(d, time.time())}
    files = {"hosts": sbfed.known_hosts_lines(boxes, peers)}
    if cfg.get("SUCCESSOR_MODE") in ("watch", "active") and members():
        for name in members():
            try:
                uid = pwd.getpwnam(name).pw_uid
            except KeyError:
                continue
            for peer, doc in peers.items():
                keys = doc.get("successor_keys")
                if not isinstance(keys, dict) or keys.get("app") != manifest()["id"] or not isinstance(keys.get("keys"), dict):
                    continue
                entry = keys["keys"].get(name)
                if not isinstance(entry, dict) or not uid or entry.get("uid") != uid:
                    continue
                key = sbfed.clean_key(entry.get("key"))
                if key and key.startswith("ssh-ed25519 "):
                    files.setdefault("member-" + name, []).append(
                        f'from="{boxes[peer]}",restrict,command="/usr/bin/python3 -I '
                        f'/usr/lib/sharedbox/sbsuccessorapp.py forced" {sbfed.key_id(key)}')
    for path in KEYS.glob("member-*"):
        if path.name not in files:
            path.unlink()
    for name, lines in files.items():
        tmp = KEYS / ("." + name)
        tmp.write_text("".join(line + "\n" for line in lines))
        tmp.chmod(0o644)
        tmp.replace(KEYS / name)


def interval(size, busy):
    # A full logical read of a large, changed history still competes with chats.
    return 24 * 60 if size >= 4 << 30 and (busy or sb.read_psi("io", include_recent=True).get("full", 0) >= 25) else INTERVAL


def refresh():
    cfg = sb.load_config()
    me = socket.gethostname().split(".")[0]
    if not members() or cfg.get("SUCCESSOR_MODE") not in ("watch", "active"):
        return
    view = site.request(cfg, me, "/view", {})
    source, epoch = view["main"], view["epoch"]
    if not view.get("ok") or me not in view.get("members", []) or source == me or source not in sb.boxes(cfg):
        return
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    rec = sb.read_json(REPORT, {})
    if (rec.get("app"), rec.get("source"), rec.get("epoch")) != (manifest()["id"], source, epoch):
        rec = {"app": manifest()["id"], "source": source, "epoch": epoch, "saved": {}, "attempt": {}}
    for name in sorted(members(), key=lambda n: rec["attempt"].get(n, 0)):
        if 0 <= time.time() - rec["saved"].get(name, 0) < interval(*rec.get("load", {}).get(name, [0, False])):
            continue
        if sbfed.role(sb.load_config()) == "primary":
            break
        rec["attempt"][name] = int(time.time())
        sb.write_json_durable(REPORT, rec, mode=0o600)
        result = account(name, "fetch", source, epoch)
        if result:
            rec["saved"][name], *load = result
            rec.setdefault("load", {})[name] = load
        else:
            print(f"Application copy failed for {name}. Kept any previous copy.", file=sys.stderr)
        sb.write_json_durable(REPORT, rec, mode=0o600)


def ready(cfg, source, epoch, *, include_old=False):
    rec = sb.read_json(REPORT, {})
    if (rec.get("app"), rec.get("source"), rec.get("epoch")) != (manifest()["id"], source, epoch):
        return {}
    return {n: t for n, t in rec["saved"].items() if n in members()
            and 0 < t <= time.time() and (include_old or time.time() - t <= FRESH)}


def arm(cfg, me, by):
    owner = sb.owner_account(cfg)
    if (not owner or not owner.pw_uid or owner.pw_name != by or cfg.get("SUCCESSOR_MODE") not in ("watch", "active")
            or {"BOX_ROLE", "SUCCESSOR_MODE"} & sb.nix_settings().keys()):
        raise ValueError("Start in watch mode as the site account with an adjustable role.")
    view = site.request(cfg, me, "/view", {})
    source, epoch = view["main"], view["epoch"]
    if (not view.get("ok") or "managed" not in view or source not in sb.boxes(cfg)
            or me not in view["members"] or me != socket.gethostname().split(".")[0]):
        raise ValueError("The referee does not confirm this group.")
    if (not sb.public_url(cfg) or not all(cfg.get(k) for k in
            ("CF_ACCESS_AUD", "CF_TEAM_DOMAIN", "CF_TUNNEL_ID"))
            or not os.path.isfile("/etc/sharedbox/cloudflared.env")):
        raise ValueError("Configure the same site, Access and tunnel on both machines first.")
    if source == me:
        if cfg["SUCCESSOR_MODE"] != "watch" or sbfed.role(cfg) != "primary":
            raise ValueError("Only the original main can start the group.")
    elif sbfed.role(cfg) != "secondary" or not ready(cfg, source, epoch):
        raise ValueError("Wait for fresh verified application copies from the current main.")
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    sb.write_json_durable(PLAN, {"app": manifest()["id"], "source": source, "epoch": epoch, "candidate": source != me}, mode=0o600)
    sb.write_json_durable(STATE / "authority.json", view, mode=0o600)
    sb.set_config({"SUCCESSOR_MODE": "active", "BOX_ROLE": "secondary"})
    subprocess.run(["systemctl", "stop", GUARD], timeout=15, check=True)


def prepare(cfg, source, epoch):
    plan = sb.read_json(PLAN, {})
    if plan != {"app": manifest()["id"], "source": source, "epoch": epoch, "candidate": True}:
        raise ValueError("Arm the returned standby after it receives new application copies.")
    copies = [t for name in ready(cfg, source, epoch, include_old=True) if (t := account(name, "check", source, epoch))]
    if not copies:
        raise ValueError("No verified application histories available")
    return min(copies)


def activate(cfg, epoch):
    plan = sb.read_json(PLAN, {})
    if plan.get("app") != manifest()["id"] or plan["epoch"] + int(plan["candidate"]) != epoch:
        raise ValueError("No application plan for this permit")
    RUN.mkdir(parents=True, exist_ok=True)
    if plan["candidate"]:
        # Each account commits its own staged directory. A failed account never opens an empty worker.
        saved = {name: stamp for name in members()
                 if (stamp := account(name, "install", plan["source"], plan["epoch"]))}
        if not saved:
            raise ValueError("No usable application histories")
        stale = sum(time.time() - t > FRESH for t in saved.values())
        warning = f" Warning: {stale} copies are over 30 minutes old." if stale else ""
        sb.write_json_durable(site.NOTICE, {"capture": min(saved.values()), "at": int(time.time()),
                              "message": f"Restored {len(saved)} of {len(members())} application histories. "
                               "Check your copy age and project folders. Running agents did not move." + warning}, mode=0o600)
    else:
        saved = members()
    sb.write_json(RUN / "members.json", list(saved))


def returned(main, capture):
    from sbadminjoin import book_load, book_save, join_lock
    if main not in sb.boxes(sb.load_config()):
        raise ValueError("Unknown main")
    with join_lock():
        book = book_load()
        book["main"] = main
        book_save(book)
    for name in members():
        account(name, "returned", main, capture if type(capture) is int else 0)
    sb.write_json_durable(site.NOTICE, {"message": f"{main} took over. Local application histories are intact. "
                          "Check for later work before arming the return."}, mode=0o600)


def units(names, *, starting=False):
    spec = manifest()
    result = list(spec["shared"])
    for name in names:
        member = spec["members"][name]
        result.extend(member["start"])
        if not starting:
            result.extend(member["onDemand"])
    return result


def stop():
    for path in RUN.glob("allow-*"):
        path.unlink(missing_ok=True)
    for unit in units(members()):
        if unit.endswith(".service"):
            try:
                Path("/sys/fs/cgroup/system.slice", unit, "cgroup.kill").write_text("1")
            except FileNotFoundError:
                pass
    subprocess.run(["systemctl", "--no-block", "stop", *units(members())], timeout=4, check=False)


def start(names):
    RUN.mkdir(parents=True, exist_ok=True)
    for name in [*names, "group.shared"]:
        (RUN / ("allow-" + name)).touch()
    subprocess.run(["systemctl", "--no-block", "start", *units(names, starting=True)], timeout=3, check=True)


def guard():
    cfg = sb.load_config()
    if cfg.get("SUCCESSOR_MODE") != "active":
        if sbfed.role(cfg) != "primary" or PLAN.exists() or not os.path.exists(sb.CONF_PATH):
            return
        start(members())
        while sb.load_config().get("SUCCESSOR_MODE") != "active":
            time.sleep(0.5)
        return
    names = sb.read_json(RUN / "members.json", [])
    if not names or not set(names).issubset(members()):
        return
    me = socket.gethostname().split(".")[0]
    epoch = sb.read_json(sbsuccessor.LEASE_RUN, {}).get("epoch")
    started = False
    while True:
        lease = sb.read_json(sbsuccessor.LEASE_RUN, {})
        now = time.clock_gettime(time.CLOCK_BOOTTIME)
        if (lease.get("main") != me or lease.get("epoch") != epoch
                or not sbsuccessor.lease_valid(lease, "role", now + min(30, sbsuccessor.PERMIT_S / 4))):
            stop()
            return
        if not started:
            start(names)
            started = True
        time.sleep(0.5)


if __name__ == "__main__":
    {"guard": guard, "refresh": refresh, "stop": stop}[sys.argv[1]]()
