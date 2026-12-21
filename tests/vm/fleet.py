#!/usr/bin/env python3
"""Spread recovery scenarios over several test hosts at once. Every lane (an independent lab: a peer VM and one
target VM under its own $VMLAB_HOME on the host) pulls the next scenario from one queue, longest first; each
scenario runs entirely on its host (run_recovery_tests.py), so only its start and end cross the network.

Before a lane starts, the host's live free memory and load are checked and the lane is skipped if it would leave
less than --keep-mb free or fewer than --keep-cores idle (other work shares these hosts).

    ./fleet.py --hosts oakhost:3,elmhost:2 [--only a,b] [--variants uefi,bios] [--mem 1024]

Each host needs ~/vmlab/src/sharedbox (this checkout) and ~/vmlab/shared/{base,keys}. Results land on each host in
~/vmlab/results/<run>/ and are copied back to $VMLAB_HOME/results/fleet-<run>/ here, with a merged summary.txt.
"""
import argparse
import json
import os
import queue
import shlex
import subprocess
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
SSH = ["ssh", "-o", "ControlMaster=no", "-o", "ControlPath=none", "-o", "ServerAliveInterval=30",
       "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
# rough minutes per scenario with recovery installed (from earlier runs): the queue starts with the longest
EST = {"full_hang_initrd": 13, "bad_kernel_vmlinuz": 8, "stale_initramfs_device_wait_hard": 6.5, "broken_fstab": 6,
       "broken_fstab_hard": 6, "sshd_down": 6, "firewall_lockout": 6, "broken_netplan_iface": 6, "broken_netplan": 4,
       "kernel_panic_at_boot": 4, "bad_kernel": 3.5, "hang": 3, "hang_no_watchdog": 4, "disk_full": 3,
       "kernel_panic_runtime_no_watchdog": 4, "kernel_panic_runtime": 2, "stale_initramfs_device_wait": 1.5,
       "kernel_panic_at_boot_grub": 1.2, "control_reboot": 1}
LOCK = threading.Lock()
TARGET_OF = {"uefi": "birchbox", "bios": "aspenbox"}


def log(msg):
    with LOCK:
        print(f"[fleet {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def verdict(r):
    return "PASS" if r.get("passed") else ("n/a" if r.get("passed") is None else "FAIL")


def ssh(host, cmd, timeout=None):
    """Run a shell command on a test host ("local" = this machine, no SSH)."""
    argv = ["bash", "-c", cmd] if host == "local" else SSH + [host, cmd]
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)


def room(host, keep_mb, keep_cores, lane_mb):
    r = ssh(host, "awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo; nproc; cut -d' ' -f1 /proc/loadavg",
            timeout=30)
    try:
        avail, ncpu, load = r.stdout.split()
        avail, ncpu, load = int(avail), int(ncpu), float(load)
    except ValueError:
        return False, f"couldn't read {host}'s load"
    ok = avail - lane_mb >= keep_mb and ncpu - load - 2 >= keep_cores  # a lane averages ~2 busy cores
    return ok, f"{host}: {avail} MB free, load {load:.1f} of {ncpu}"


def lane_worker(host, variant, idx, q, run_id, env, results, reuse=False):
    home = f"~/vmlab/lane-{variant}-f{idx}"
    env = dict(env)
    # overlays on tmpfs only where memory is plentiful: a lane's overlays grow to 1-2 GB (startup images are rebuilt
    # inside the VMs); elsewhere they sit on disk, still instant (a qcow2 overlay, no copy)
    avail = ssh(host, "awk '/MemAvailable/{print int($2/1024)}' /proc/meminfo", timeout=30).stdout.strip()
    if not avail.isdigit() or int(avail) < 16384:
        env.pop("VMLAB_OVERLAY_DIR", None)
    envs = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items())
    base = f"mkdir -p ~/vmlab/results/{run_id} && cd ~/vmlab/src/sharedbox/tests/vm && export VMLAB_HOME={home} {envs};"
    t0 = time.time()
    snap = f"{home}/vms/{TARGET_OF[variant]}/snapshots/recovery/disk.qcow2"
    if reuse and ssh(host, f"test -e {snap} && test -e {home}/vms/oakbox/snapshots/recovery/disk.qcow2",
                     timeout=30).returncode == 0:
        r = subprocess.CompletedProcess([], 0, "rc=0", "")
    else:
        r = ssh(host, base + f" python3 parallel.py _prepare {home} ~/vmlab/shared {variant} > {home}.prepare.log 2>&1;"
                             f" echo rc=$?", timeout=3600)
    if "rc=0" not in r.stdout:
        log(f"{host} {variant}-{idx}: lane failed to prepare (see {home}.prepare.log there); its scenarios go back")
        return
    log(f"{host} {variant}-{idx}: ready in {time.time() - t0:.0f}s")
    while True:
        try:
            sc = q.get_nowait()
        except queue.Empty:
            ssh(host, base + " python3 vmlab.py down oakbox birchbox aspenbox --hard >/dev/null 2>&1;"
                             f" rm -f {env.get('VMLAB_OVERLAY_DIR', '/nonexistent')}/lane-{variant}-f{idx}-*.qcow2",
                timeout=300)
            log(f"{host} {variant}-{idx}: done, VMs stopped")
            return
        out = f"~/vmlab/results/{run_id}/{host}-{variant}-{idx}-{sc}"
        t1 = time.time()
        ssh(host, base + f" python3 run_recovery_tests.py --mode recovery --snapshot recovery --variants {variant}"
                         f" --only {sc} --out {out} > {out}.log 2>&1", timeout=3 * 3600)
        got = ssh(host, f"cat {out}/summary.json 2>/dev/null", timeout=60).stdout
        try:
            res = json.loads(got)[0]
        except (ValueError, IndexError):
            res = {"scenario": sc, "variant": variant, "passed": False, "error": "no result"}
        res["host"] = host
        res["wall_s"] = round(time.time() - t1, 1)
        with LOCK:
            results.append(res)
        log(f"{host} {variant}-{idx}: {sc} -> {verdict(res)} "
            f"({res.get('total_seconds')}s on the host)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hosts", required=True, help="host:lanes[:variant],... (lanes alternate uefi/bios unless given)")
    ap.add_argument("--only")
    ap.add_argument("--variants", default="uefi,bios")
    ap.add_argument("--mem", default="2048", help="MiB per VM (1024 is too little: a hung initramfs then dies of memory, which changes the test)")
    ap.add_argument("--keep-mb", type=int, default=4096)
    ap.add_argument("--keep-cores", type=int, default=1)
    ap.add_argument("--overlay-dir", default="", help="tmpfs for overlays (lanes write GBs while building)")
    ap.add_argument("--reuse-lanes", action="store_true", help="a lane whose 'recovery' snapshot exists isn't rebuilt")
    a = ap.parse_args()
    scs = [s["name"] for s in json.loads((HERE / "scenarios.json").read_text())["scenarios"]]
    if a.only:
        scs = [s for s in scs if s in a.only.split(",")]
    variants = a.variants.split(",")
    queues = {v: queue.Queue() for v in variants}
    for sc in sorted(scs, key=lambda s: -EST.get(s, 5)):
        for v in variants:
            queues[v].put(sc)
    run_id = time.strftime("fleet-%Y%m%d-%H%M%S")
    env = {"VMLAB_MEM": a.mem, **({"VMLAB_OVERLAY_DIR": a.overlay_dir} if a.overlay_dir else {})}
    lane_mb = 2 * int(a.mem) + 700
    results, threads = [], []
    for spec in a.hosts.split(","):
        parts = spec.split(":")
        host, n, only_v = parts[0], (parts[1] if len(parts) > 1 else "1"), (parts[2] if len(parts) > 2 else "")
        for i in range(int(n or 1)):
            v = only_v or variants[i % len(variants)]
            ok, why = room(host, a.keep_mb, a.keep_cores, lane_mb)
            if not ok:
                log(f"not starting lane {i} on {host}: {why}")
                continue
            log(f"lane {v}-{i} on {host} ({why})")
            t = threading.Thread(target=lane_worker, args=(host, v, i, queues[v], run_id, env, results, a.reuse_lanes), daemon=True)
            t.start()
            threads.append(t)
            time.sleep(20)  # let the lane's VMs take their memory before the next room check
    for t in threads:
        t.join()
    left = {v: q.qsize() for v, q in queues.items() if q.qsize()}
    lines = [f"{r['scenario']:36} {r['variant']:5} {verdict(r):4}  {r.get('host', ''):12} "
             f"total={r.get('total_seconds')}s  first-ssh={(r.get('probes_first_true_s') or {}).get('host_ssh')}"
             f"  recovery-ssh={(r.get('probes_first_true_s') or {}).get('peer_recovery_ssh')}"
             + (f"  error={r['error']}" if r.get("error") else "") for r in results]
    outdir = Path(os.environ.get("VMLAB_HOME", Path.home() / "vmlab-recovery")) / "results" / run_id
    outdir.mkdir(parents=True, exist_ok=True)
    (outdir / "summary.json").write_text(json.dumps(results, indent=1))
    (outdir / "summary.txt").write_text("\n".join(sorted(lines)) + (f"\nnot run: {left}\n" if left else "\n"))
    print("\n".join(sorted(lines)))
    if left:
        print(f"not run (no lane had room): {left}")


if __name__ == "__main__":
    main()
