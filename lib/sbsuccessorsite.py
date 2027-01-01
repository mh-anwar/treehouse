"""One dedicated public T3. Never repurpose a personal T3 or restore over an existing home."""

import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

import sbcommon as sb
import sbfed
import sbsuccessor
import sbt3refresh
import sbwitness

SITE = "sharedbox-successor-t3.service"
PLAN = os.path.join(sb.STATE_DIR, "successor", "site.json")
NOTICE = os.path.join(sb.STATE_DIR, "successor", "notice.json")


def request(cfg, me, path, payload):
    keys = sbwitness.member_keys(me, sb.boxes(cfg))
    return sbwitness.named(sbwitness.post(cfg["SUCCESSOR_WITNESS"], path, sbwitness.member_id(keys[me]),
                                         payload, os.path.join(sbfed.FED_ETC, "box_ed25519")), keys)


def endpoint(cfg):
    port, home = sb.owner_site_t3(cfg)
    host = cfg.get("GATE_BACKEND_HOST") or "tailscale"
    if host == "tailscale":
        host = sb.tailscale_ip4()
    if not host or not home or port == int(cfg["OWNER_T3_PORT"]) or port < 1024:
        raise ValueError("Set up a separate public T3 home and port first.")
    return host, port, home


def arm(cfg, me, by):
    owner = sb.owner_account(cfg)
    if cfg.get("SUCCESSOR_MODE") != "watch" or not owner or not owner.pw_uid or by != owner.pw_name:
        raise ValueError("Start with box successor watch as the site owner account.")
    if {"BOX_ROLE", "SUCCESSOR_MODE", "OWNER_SITE_T3"} & sb.nix_settings().keys():
        raise ValueError("The role, mode and public T3 home must be adjustable on this machine.")
    if (not sb.public_url(cfg) or not all(cfg.get(k) for k in
            ("CF_ACCESS_AUD", "CF_TEAM_DOMAIN", "CF_TUNNEL_ID", "CF_OWNER_EMAILS"))
            or not os.path.isfile("/etc/sharedbox/cloudflared.env") or not sb.t3_box_version()):
        raise ValueError("Prepare the same tunnel, Access sign-in and T3 installation on both machines first.")
    if me != socket.gethostname().split(".")[0].lower():
        raise ValueError("The linked machine name must match its host name.")
    host, port, home = endpoint(cfg)
    with socket.socket() as sock:
        sock.bind((host, port))
    view = request(cfg, me, "/view", {})
    if not view.get("ok") or "managed" not in view or me not in view["members"]:
        raise ValueError("Update the referee and register this machine first.")
    main = view["main"]
    primary = sbfed.role(cfg) == "primary"
    if primary != (main == me) or main not in sb.boxes(cfg):
        raise ValueError("The local role and the referee disagree.")
    if primary:
        if home == owner.pw_dir or os.path.realpath(home) != home or os.stat(home).st_uid != owner.pw_uid or not (
                Path(home) / ".t3/userdata/statev2.sqlite").is_file():
            raise ValueError("The main needs an existing dedicated T3 history belonging to the site account.")
    elif sbt3refresh.target(cfg) != me or not sbt3refresh.locally_verified(cfg, me, main):
        raise ValueError("Enable copies and verify a current history from the main machine first.")
    os.makedirs(os.path.dirname(PLAN), mode=0o700, exist_ok=True)
    sb.write_json_durable(PLAN, {"source": main, "epoch": view["epoch"], "home": home if primary else "",
                                 "candidate": not primary}, mode=0o600)
    sb.write_json_durable(os.path.join(sb.STATE_DIR, sbsuccessor.AUTHORITY_REL), view, mode=0o600)
    sb.set_config({"BOX_ROLE": "secondary", "SUCCESSOR_MODE": "active"})


def prepare(cfg, main, epoch):
    """Stage before the conditional write. A lost grant can only resume this exact generation."""
    plan = sb.read_json(PLAN, {})
    if not plan.get("candidate") or plan["source"] != main or plan["epoch"] != epoch:
        raise ValueError("This machine is not armed for this main and generation.")
    owner = sb.owner_account(cfg)
    rec = sbt3refresh.report(cfg, sbt3refresh.target(cfg), int(time.time()))
    if (not owner or not owner.pw_uid or not rec or rec["source"] != main or rec["locked"] or not rec["t3"]):
        raise ValueError("No recent verified history for the current main machine.")
    cmd = sbt3refresh._owner_command(owner, "recover", main) + ["--json"]
    r = subprocess.run(cmd, cwd="/", stdin=subprocess.DEVNULL, capture_output=True, text=True,
                       check=False, timeout=sbt3refresh.VERIFY_SECONDS)
    result = json.loads(r.stdout)
    home = result.get("home", "")
    prefix = str(Path(owner.pw_dir) / ".treehouse-standby" / main / "recovered-")
    if (r.returncode or not result.get("ok") or result.get("machine") != main
            or not re.fullmatch(re.escape(prefix) + "[a-z0-9_]+", home)):
        raise ValueError("Could not restore the verified history into a new home.")
    if type(result.get("capture")) is not int:
        raise ValueError("The restored history did not pass its writable check.")
    plan.update(home=home, capture=result["capture"])
    sb.write_json_durable(PLAN, plan, mode=0o600)
    return plan["capture"]


def returned(main, capture):
    """File times are a warning, never a merge decision. Include uncheckpointed commits."""
    plan = sb.read_json(PLAN, {})
    home = plan.get("home")
    if not home:
        return
    from sbadminjoin import book_load, book_save, join_lock
    if main not in sb.boxes(sb.load_config()):
        raise ValueError("The new main is not a trusted linked machine.")
    with join_lock():
        book = book_load()
        book["main"] = main
        book_save(book)
    warning = "Check it for later work before merging anything."
    if type(capture) is int and capture > 0:
        for suffix in ("", "-wal"):
            try:
                if os.stat(os.path.join(home, ".t3/userdata/statev2.sqlite" + suffix)).st_mtime > capture:
                    warning = "The local history changed after the copy. Review it for missing work."
                    break
            except OSError:
                continue
    sb.write_json_durable(NOTICE, {"message": f"{main} took over. This machine is a standby. "
                           f"The original T3 home is intact. {warning}"}, mode=0o600)


def activate(cfg, epoch):
    plan = sb.read_json(PLAN, {})
    if not plan.get("home") or epoch != plan["epoch"] + int(plan["candidate"]):
        raise ValueError("No prepared public history for this generation.")
    _, port, home = endpoint(cfg)
    if home != plan["home"]:
        sb.set_config({"OWNER_SITE_T3": f"{port} {plan['home']}"})
    subprocess.run(["systemctl", "restart", "sharedbox-gate.service"], check=True, timeout=30)
    if plan["candidate"] and not sb.read_json(NOTICE, {}).get("capture"):
        sb.write_json_durable(NOTICE, {"capture": plan["capture"], "at": int(time.time()),
            "message": "T3 uses a verified copy. Later work may be missing. Running agents and project files did not move."},
            mode=0o600)


def serve():
    """Supervise the writer independently of the daemon and system manager."""
    cfg = sb.load_config()
    owner = sb.owner_account(cfg)
    host, port, home = endpoint(cfg)
    plan = sb.read_json(PLAN, {})
    if (not owner or not owner.pw_uid or cfg.get("SUCCESSOR_MODE") != "active"
            or home != plan.get("home") or sbfed.role(cfg) != "primary"):
        raise ValueError("No permit for this public T3.")
    db = Path(home) / ".t3/userdata/statev2.sqlite"
    if db.resolve() != db or not db.is_file() or db.stat().st_uid != owner.pw_uid or not db.stat().st_size:
        raise ValueError("The prepared site history is missing or belongs to another account.")
    # The service has a private cgroup. Open its kill switch before starting any writer.
    group = Path("/proc/self/cgroup").read_text().strip().split("::")[-1]
    if os.path.basename(group) != SITE:
        raise ValueError("Run only inside the public T3 service.")
    with open("/sys/fs/cgroup" + group + "/cgroup.kill", "w") as kill:
        env = dict(HOME=owner.pw_dir, USER=owner.pw_name, LOGNAME=owner.pw_name,
                   PATH="/usr/local/bin:/run/current-system/sw/bin:/usr/bin:/bin",
                   T3CODE_HOST=host, T3CODE_PORT=str(port), T3CODE_NO_BROWSER="1", T3CODE_PROJECT_ROOT=owner.pw_dir)
        proc = subprocess.Popen(["/usr/local/bin/t3", "serve", "--base-dir", home + "/.t3"],
                                cwd=owner.pw_dir, env=env, user=owner.pw_uid, group=owner.pw_gid,
                                extra_groups=os.getgrouplist(owner.pw_name, owner.pw_gid))
        me = sbfed.self_name(sb.boxes(cfg), "", os.uname().nodename)
        epoch = plan["epoch"] + int(plan["candidate"])
        while proc.poll() is None:
            lease = sb.read_json(sbsuccessor.LEASE_RUN, {})
            if (not sbsuccessor.lease_valid(lease, "role", time.clock_gettime(time.CLOCK_BOOTTIME))
                    or lease.get("epoch") != epoch or lease.get("main") != me):
                kill.write("1")
                kill.flush()
                return
            time.sleep(1)
        raise SystemExit(proc.returncode or 1)
