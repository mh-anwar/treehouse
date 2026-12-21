#!/usr/bin/env python3
"""Run boot-safety / remote-recovery scenarios in vmlab VMs and record what happened.

For each scenario and variant: restore the target VM's 'clean' snapshot, boot it, optionally run the setup hook
(install the recovery component), inject the fault, let it bite (reboot), then watch for up to `timeout` seconds:
host SSH (harness path), ping + SSH from the peer VM over the private LAN, the serial console of every boot since
the injection, and QEMU events (WATCHDOG, RESET, GUEST_PANICKED). The verdict compares that against the scenario's
baseline_expect (--mode baseline) or expect (--mode recovery).

    run_recovery_tests.py --mode baseline                       # every scenario, uefi, no recovery software
    run_recovery_tests.py --mode recovery --only stale_initramfs_device_wait,broken_fstab --variants uefi,bios \\
        --setup-cmd '{vmlab} push {vm} {repo} /opt/sharedbox && {vmlab} ssh {vm} sudo /opt/sharedbox/lib/sharedbox-recovery setup'

Setup hook placeholders: {vm} target name, {peer} peer name, {variant}, {repo} repo checkout (sharedbox/),
{vmlab} the vmlab.py command, {result_dir}. Also exported as VMLAB_VM, VMLAB_PEER, VMLAB_VARIANT, VMLAB_REPO,
VMLAB_CMD, VMLAB_RESULT_DIR. Runs on the host with a shell; non-zero exit = scenario error.

Results: $VMLAB_HOME/results/<mode>/<scenario>-<variant>/ (result.json, serial-boot-NNN.log, events.jsonl,
inject.txt, screen.png) and $VMLAB_HOME/results/<mode>/summary.{json,txt}. Safe to run unattended in the background.
"""

import argparse
import json
import re
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import faults  # noqa: E402
import vmlab  # noqa: E402

REPO = HERE.parent.parent
VMLAB_CMD = f"{shlex.quote(sys.executable)} {shlex.quote(str(HERE / 'vmlab.py'))}"
TARGETS = {"uefi": "birchbox", "bios": "aspenbox"}
PEER = "oakbox"
PROBE_EVERY = float(__import__("os").environ.get("VMLAB_PROBE_EVERY", "2"))  # seconds between probe rounds
SNAPSHOT = "clean"   # --snapshot: the state every scenario starts from (e.g. "recovery": installed once, see
                     # make_recovery_snapshot.py), for the target VMs and the peer alike


def log(msg):
    print(f"[runner {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ensure_vm(name, variant):
    st = vmlab.load_state(name, must=False)
    if st is None or not st.get("personalized"):
        log(f"creating {name} ({variant})")
        vmlab.main(["up", name, "--variant", variant])
        vmlab.stop(name)
    return vmlab.load_state(name)


def ensure_peer():
    ensure_vm(PEER, "uefi")
    if not vmlab.is_running(PEER) or not vmlab.ssh_ok(PEER):
        if vmlab.is_running(PEER):
            vmlab.stop(PEER, hard=True)
        vmlab.restore(PEER, SNAPSHOT)
        vmlab.start(PEER)
        r = vmlab.wait_boot(PEER, timeout=300)
        if not r["ok"]:
            raise RuntimeError(f"peer {PEER} did not boot: {r}")
    vmlab.refresh_hosts(PEER)


def peer_probe(target_ip, what, target=""):
    if what == "ping":
        cmd = f"ping -c1 -W2 {target_ip} >/dev/null"
    elif what == "recovery":  # how another machine gets in when normal SSH is broken (only with recovery installed)
        cmd = f"sudo test -x /usr/lib/sharedbox/sharedbox-recovery && sudo /usr/lib/sharedbox/sharedbox-recovery ssh {target} true"
    else:
        cmd = (f"ssh -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -o BatchMode=yes "
               f"-o ConnectTimeout=5 lab@{target_ip} true")
    try:
        r = vmlab.ssh(PEER, cmd, check=False, timeout=20)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def eval_pred(p, obs):
    """Returns (ok, explanation)."""
    if "any" in p:
        subs = [eval_pred(s, obs) for s in p["any"]]
        return any(ok for ok, _ in subs), "any(" + "; ".join(e for _, e in subs) + ")"
    if "probe" in p:
        first = obs["probes_first_true"].get(p["probe"])
        want = p.get("is", True)
        ok = (first is not None) if want else (first is None)
        seen = f"first true at +{first:.0f}s" if first is not None else "never true"
        return ok, f"{p['probe']} {'reachable' if want else 'unreachable'} expected: {seen}"
    if "stage" in p:
        want = p["stage"] if isinstance(p["stage"], list) else [p["stage"]]
        got = obs["last_boot"]["stage"] if obs["last_boot"] else "no_boot"
        return got in want, f"stage {got} in {want}"
    if "serial" in p:
        hit = re.search(p["serial"], obs["serial_text"]) is not None
        want = p.get("is", True)
        return hit == want, f"serial /{p['serial']}/ {'found' if hit else 'absent'}"
    if "event" in p:
        n = sum(1 for e in obs["events"] if e["event"] == p["event"])
        return n >= p.get("min", 1), f"event {p['event']} x{n} (min {p.get('min', 1)})"
    if "kernel" in p:
        k = (obs["last_boot"] or {}).get("kernel") or ""
        return re.search(p["kernel"], k) is not None, f"kernel {k!r} ~ /{p['kernel']}/"
    if "cmdline" in p:
        c = (obs["last_boot"] or {}).get("cmdline") or ""
        return re.search(p["cmdline"], c) is not None, f"cmdline {c[:80]!r} ~ /{p['cmdline']}/"
    if "guest" in p:
        r = vmlab.ssh(obs["vm"], p["guest"], check=False, timeout=30)
        ok = (r.returncode == 0) == p.get("is", True)
        return ok, f"guest `{p['guest']}` exit {r.returncode}"
    return False, f"unknown predicate {p}"


def only_positive(preds):
    for p in preds:
        if "any" in p:
            if not only_positive(p["any"]):
                return False
        elif "probe" in p and p.get("is", True) is False:
            return False
        elif "serial" in p and p.get("is", True) is False:
            return False
        elif "guest" in p:
            return False  # judged once, at the end
    return True


def run_scenario(sc, variant, mode, setup_cmd, out_root):
    vm = TARGETS[variant]
    rdir = out_root / f"{sc['name']}-{variant}"
    if rdir.exists():
        shutil.rmtree(rdir)
    rdir.mkdir(parents=True)
    res = {"scenario": sc["name"], "variant": variant, "mode": mode, "vm": vm, "peer": PEER,
           "fault": sc["fault"], "params": sc.get("params", {}), "started": vmlab.now_iso(), "timings": {}}
    t0 = time.time()
    st = ensure_vm(vm, variant)
    if vmlab.is_running(vm):
        vmlab.stop(vm, hard=True)
    vmlab.restore(vm, SNAPSHOT)
    st = vmlab.load_state(vm)
    st["watchdog_action"] = sc.get("watchdog_action", "reset")
    vmlab.save_state(st)
    vmlab.start(vm)
    r = vmlab.wait_boot(vm, timeout=300)
    if not r["ok"]:
        raise RuntimeError(f"{vm} snapshot {SNAPSHOT} did not boot: {r}")
    vmlab.refresh_hosts(vm)
    res["timings"]["clean_boot_s"] = round(time.time() - t0, 1)

    if setup_cmd:
        ts = time.time()
        cmd = setup_cmd.format(vm=vm, peer=PEER, variant=variant, repo=shlex.quote(str(REPO)), vmlab=VMLAB_CMD,
                               result_dir=shlex.quote(str(rdir)))
        env = dict(**__import__("os").environ, VMLAB_VM=vm, VMLAB_PEER=PEER, VMLAB_VARIANT=variant,
                   VMLAB_REPO=str(REPO), VMLAB_CMD=VMLAB_CMD, VMLAB_RESULT_DIR=str(rdir))
        log(f"setup hook: {cmd}")
        sr = subprocess.run(cmd, shell=True, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            timeout=1800)
        (rdir / "setup.txt").write_text(sr.stdout)
        res["setup"] = {"cmd": cmd, "exit": sr.returncode, "seconds": round(time.time() - ts, 1)}
        if sr.returncode != 0:
            raise RuntimeError(f"setup hook failed ({sr.returncode}): {sr.stdout[-1500:]}")
        if not vmlab.ssh_ok(vm):  # the hook may have rebooted the VM
            r = vmlab.wait_boot(vm, timeout=300)
            if not r["ok"]:
                raise RuntimeError("VM not reachable after the setup hook")

    lan_ip = st["lan_ip"]
    boot_before = vmlab.current_boot(vm)["boot"]
    t_inject = time.time()
    if sc["fault"] == "none":
        inj = {"fault": "none", "output": "", "reboot": sc.get("reboot", "soft")}
        if inj["reboot"] == "soft":
            vmlab.ssh(vm, "sudo systemd-run --on-active=2 systemctl reboot", check=False, timeout=20)
        elif inj["reboot"] == "hard":
            vmlab.ssh(vm, "sudo sh -c 'sync; echo 1 > /proc/sys/kernel/sysrq; "
                          "systemd-run --on-active=2 sh -c \"echo b > /proc/sysrq-trigger\"'", check=False, timeout=20)
    else:
        reboot = sc.get("reboot")
        inj = faults.inject(vm, sc["fault"], reboot=reboot, **sc.get("params", {}))
        if inj.get("exit"):
            (rdir / "inject.txt").write_text(inj["output"])
            raise RuntimeError(f"injector failed ({inj['exit']}): {inj['output'][-1500:]}")
    (rdir / "inject.txt").write_text(inj.get("output", ""))
    res["inject"] = {"reboot": inj.get("reboot"), "output_tail": vmlab.tail_text(inj.get("output", ""), 25)}
    log(f"{sc['name']}/{variant}: injected, watching for {sc['timeout']}s")

    # If the fault reboots, don't let the still-alive old boot satisfy the probes.
    if inj.get("reboot") in ("soft", "hard"):
        deadline = time.time() + 60
        while time.time() < deadline and vmlab.current_boot(vm)["boot"] == boot_before:
            time.sleep(0.5)
        res["timings"]["reboot_started_s"] = round(time.time() - t_inject, 1)

    if sc.get("wait_reboot"):
        deadline = time.time() + float(sc["wait_reboot"])
        while time.time() < deadline and vmlab.current_boot(vm)["boot"] == boot_before:
            time.sleep(0.5)
        res["timings"]["fault_restart_s"] = round(time.time() - t_inject, 1) \
            if vmlab.current_boot(vm)["boot"] != boot_before else None
        log(f"  the VM restarted after {res['timings']['fault_restart_s']}s" if res["timings"]["fault_restart_s"]
            else "  the VM never restarted")

    preds = sc.get("baseline_expect" if mode == "baseline" else "expect", [])
    early = bool(preds) and only_positive(preds)
    probes_first = {}
    timeline = []
    obs = {"vm": vm}
    while True:
        el = time.time() - t_inject
        cur = {"t": round(el, 1), "boot": vmlab.current_boot(vm)["boot"], "status": vmlab.vm_status(vm)}
        if cur["status"] == "running":
            cur["host_ssh"] = vmlab.ssh_ok(vm, timeout=10)
            cur["peer_lan_ping"] = peer_probe(lan_ip, "ping")
            cur["peer_lan_ssh"] = peer_probe(lan_ip, "ssh")
            cur["peer_recovery_ssh"] = peer_probe(lan_ip, "recovery", vm) if mode == "recovery" else False
        else:
            cur.update(host_ssh=False, peer_lan_ping=False, peer_lan_ssh=False, peer_recovery_ssh=False)
        for k in ("host_ssh", "peer_lan_ping", "peer_lan_ssh", "peer_recovery_ssh"):
            if cur[k] and k not in probes_first:
                probes_first[k] = el
        if not timeline or {k: v for k, v in timeline[-1].items() if k != "t"} != {k: v for k, v in cur.items()
                                                                                   if k != "t"}:
            timeline.append(cur)
            log(f"  +{el:.0f}s boot#{cur['boot']} {cur['status']} host_ssh={cur['host_ssh']} "
                f"lan_ping={cur['peer_lan_ping']} lan_ssh={cur['peer_lan_ssh']} recovery_ssh={cur.get('peer_recovery_ssh')}")
        if early:
            since = boot_before + 1 if inj.get("reboot") in ("soft", "hard") else boot_before
            bl = vmlab.classify(vm, since_boot=since)
            obs.update(probes_first_true=probes_first, last_boot=bl[-1] if bl else None,
                       serial_text="".join(vmlab.boot_text(vm, b["boot"]) for b in bl),
                       events=vmlab.read_events(vm, t_inject))
            if all(eval_pred(p, obs)[0] for p in preds):
                log("  expectation met, stopping early")
                break
        if el >= sc["timeout"]:
            break
        time.sleep(max(0.0, PROBE_EVERY - (time.time() - t_inject - el)))

    # evidence
    boots = vmlab.classify(vm, since_boot=boot_before + 1) if inj.get("reboot") in ("soft", "hard") \
        else vmlab.classify(vm, since_boot=boot_before)
    serial_text = ""
    for b in boots:
        shutil.copyfile(b["log"], rdir / f"serial-boot-{b['boot']:03d}.log")
        serial_text += vmlab.boot_text(vm, b["boot"])
    (rdir / "serial-clean.txt").write_text(serial_text)
    events = vmlab.read_events(vm, t_inject)
    (rdir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    try:
        if vmlab.vm_status(vm) != "stopped":
            vmlab.qmp(vm, "screendump", filename=str(rdir / "screen.ppm"))
            subprocess.run(["convert", str(rdir / "screen.ppm"), str(rdir / "screen.png")], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if (rdir / "screen.png").exists():
                (rdir / "screen.ppm").unlink()
    except Exception:  # noqa: BLE001
        pass
    obs.update(probes_first_true=probes_first, last_boot=boots[-1] if boots else None, serial_text=serial_text,
               events=events)
    verdicts = [dict(pred=p, ok=ok, why=why) for p in preds for ok, why in [eval_pred(p, obs)]]
    res.update({
        "finished": vmlab.now_iso(),
        "watch_seconds": round(time.time() - t_inject, 1),
        "total_seconds": round(time.time() - t0, 1),
        "watchdog_action": st["watchdog_action"],
        "probes_first_true_s": {k: round(v, 1) for k, v in probes_first.items()},
        "timeline": timeline,
        "boots": [{k: v for k, v in b.items() if k != "log"} for b in boots],
        "final_stage": boots[-1]["stage"] if boots else "no_boot",
        "events": [{"event": e["event"], "t": round(e["ts"] - t_inject, 1), "data": e.get("data")} for e in events
                   if e["event"] not in ("VMLAB_BOOT",)],
        "console_tail": vmlab.tail_text(serial_text, 40),
        "verdicts": verdicts,
        "passed": all(v["ok"] for v in verdicts) if verdicts else None,
        "evidence_dir": str(rdir),
    })
    if sc.get("wait_reboot") and mode == "recovery" and not res["timings"].get("fault_restart_s"):
        # the fault never made the VM restart: SSH answering proves nothing about recovering from it
        res["verdicts"].append({"pred": "the VM restarted after the fault", "ok": False, "why": "it never did"})
        res["passed"] = False
    (rdir / "result.json").write_text(json.dumps(res, indent=2, default=str))
    vmlab.stop(vm, hard=True)
    return res


def human(res):
    lines = [f"== {res['scenario']} [{res['variant']}] mode={res['mode']} "
             f"-> {'PASS' if res.get('passed') else ('n/a' if res.get('passed') is None else 'FAIL')}"
             f"  ({res.get('total_seconds', '?')}s total, watched {res.get('watch_seconds', '?')}s)"]
    if res.get("error"):
        lines.append(f"   ERROR: {res['error']}")
        return "\n".join(lines)
    lines.append(f"   final stage: {res['final_stage']}; boots after injection: {len(res['boots'])}; "
                 f"reachable: {res['probes_first_true_s'] or 'never'}")
    evs = [e["event"] for e in res["events"] if e["event"] in ("WATCHDOG", "GUEST_PANICKED", "RESET")]
    if evs:
        lines.append(f"   qemu events: {', '.join(evs)}")
    for b in res["boots"][-3:]:
        mk = ", ".join(f"{k}" for k in b["markers"])
        lines.append(f"   boot {b['boot']}: stage={b['stage']} kernel={b['kernel']} markers=[{mk}]")
    for v in res["verdicts"]:
        lines.append(f"   [{'ok' if v['ok'] else 'XX'}] {v['why']}")
    lines.append(f"   evidence: {res['evidence_dir']}")
    return "\n".join(lines)


def update_summary(out_root, res):
    """summary.json/.txt cover every scenario+variant in out_root (latest result each); safe for parallel runners."""
    import fcntl
    with open(out_root / ".summary.lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        sp = out_root / "summary.json"
        rows = json.loads(sp.read_text()) if sp.exists() else []
        rows = [r for r in rows if (r["scenario"], r["variant"]) != (res["scenario"], res["variant"])]
        rows.append({k: res.get(k) for k in ("scenario", "variant", "mode", "passed", "final_stage",
                                             "probes_first_true_s", "total_seconds", "watch_seconds", "error",
                                             "evidence_dir", "finished")})
        rows.sort(key=lambda r: (r["scenario"], r["variant"]))
        sp.write_text(json.dumps(rows, indent=2, default=str))
        texts = []
        for r in rows:
            rj = Path(r["evidence_dir"]) / "result.json" if r.get("evidence_dir") else None
            texts.append(human(json.loads(rj.read_text())) if rj and rj.exists() and not r.get("error") else human(r))
        (out_root / "summary.txt").write_text("\n\n".join(texts) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenarios", default=str(HERE / "scenarios.json"))
    ap.add_argument("--only", help="comma list of scenario names")
    ap.add_argument("--variants", default="uefi", help="uefi,bios")
    ap.add_argument("--mode", choices=["baseline", "recovery"], default="baseline")
    ap.add_argument("--setup-cmd", help="host shell command run after the clean boot, before the fault")
    ap.add_argument("--out", help="results dir (default $VMLAB_HOME/results/<mode>)")
    ap.add_argument("--keep-peer", action="store_true", help="leave the peer VM running at the end")
    ap.add_argument("--snapshot", default="clean", help="snapshot every scenario starts from (default clean; "
                    "'recovery' = recovery installed once by make_recovery_snapshot.py, no setup hook needed)")
    a = ap.parse_args()
    global SNAPSHOT
    SNAPSHOT = a.snapshot
    if SNAPSHOT != "clean":  # the peer must start from the same snapshot too
        if vmlab.is_running(PEER):
            vmlab.stop(PEER, hard=True)
    if a.mode == "recovery" and not a.setup_cmd and SNAPSHOT == "clean":
        log("warning: --mode recovery without --setup-cmd runs the faults with nothing installed")
    data = json.loads(Path(a.scenarios).read_text())
    scs = data["scenarios"]
    if a.only:
        want = a.only.split(",")
        scs = [s for s in scs if s["name"] in want]
        missing = set(want) - {s["name"] for s in scs}
        if missing:
            sys.exit(f"unknown scenarios: {missing}")
    for s in scs:
        if s["fault"] != "none" and s["fault"] not in faults.FAULTS:
            sys.exit(f"{s['name']}: unknown fault {s['fault']}")
    out_root = Path(a.out) if a.out else vmlab.HOME / "results" / a.mode
    out_root.mkdir(parents=True, exist_ok=True)
    variants = a.variants.split(",")
    log(f"{len(scs)} scenarios x {variants}, mode {a.mode}, results in {out_root}")
    t0 = time.time()
    results = []
    try:
        ensure_peer()
        for s in scs:
            for v in variants:
                log(f"--- {s['name']} [{v}]")
                try:
                    res = run_scenario(s, v, a.mode, a.setup_cmd, out_root)
                except (Exception, SystemExit) as e:  # noqa: BLE001
                    res = {"scenario": s["name"], "variant": v, "mode": a.mode, "error": str(e), "passed": False}
                    log(f"  error: {e}")
                    vm = TARGETS[v]
                    if vmlab.is_running(vm):
                        vmlab.stop(vm, hard=True)
                    ensure_peer()
                results.append(res)
                print(human(res), flush=True)
                update_summary(out_root, res)
    finally:
        if not a.keep_peer and vmlab.is_running(PEER):
            vmlab.stop(PEER, hard=True)
        vmlab.maybe_stop_hub()
    log(f"done in {time.time() - t0:.0f}s; summary of every result in {out_root}: {out_root / 'summary.txt'}")
    bad = [r for r in results if r.get("passed") is False]
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
