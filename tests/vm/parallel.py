#!/usr/bin/env python3
"""Run recovery scenarios in parallel: each lane is a whole independent lab (its own $VMLAB_HOME with a peer VM and
one target VM, its own LAN hub, sockets and ports) sharing one set of read-only base images. Each lane builds its
own 'recovery' snapshot (make_recovery_snapshot.py), then runs its share of the scenarios from it.

    ./parallel.py --root ~/vmlab --lanes uefi=3,bios=3 [--only a,b,c] [--mode recovery]

--root holds shared/ (base/, keys/: from `vmlab.py build`, or copied from another host) and lane-<variant>-<n>/.
Results: <root>/results/<run>/<lane>/ plus a merged summary.txt. Sizing: a lane is 2 VMs (2 vCPU, 2 GiB each).
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
TARGET = {"uefi": "birchbox", "bios": "aspenbox"}
PEER = "oakbox"


def log(msg):
    print(f"[parallel {time.strftime('%H:%M:%S')}] {msg}", flush=True)


def lane_env(home):
    return dict(os.environ, VMLAB_HOME=str(home))


def link_shared(home, shared):
    """The lane's directory, with base/ and keys/ shared from <root>/shared."""
    home.mkdir(parents=True, exist_ok=True)
    for d in ("base", "keys"):
        link = home / d
        if not link.exists():
            link.symlink_to(shared / d)


def verdict(r):
    return "PASS" if r.get("passed") else ("n/a" if r.get("passed") is None else "FAIL")


def prepare(home, shared, variant):
    """The lane's directory (base and keys shared), its two VMs created and personalized (snapshot 'clean'), then
    the recovery code installed once (snapshot 'recovery')."""
    link_shared(home, shared)
    env = lane_env(home)
    vm = [sys.executable, str(HERE / "vmlab.py")]
    for name, var in ((PEER, "uefi"), (TARGET[variant], variant)):
        if not (home / "vms" / name / "snapshots" / "clean").exists():
            subprocess.run(vm + ["up", name, "--variant", var], env=env, check=True)
    subprocess.run([sys.executable, str(HERE / "make_recovery_snapshot.py"), PEER, TARGET[variant]], env=env,
                   check=True)


def lane_run(home, variant, scenarios, out, mode):
    env = lane_env(home)
    cmd = [sys.executable, str(HERE / "run_recovery_tests.py"), "--mode", mode, "--variants", variant,
           "--only", ",".join(scenarios), "--out", str(out)]
    if mode == "recovery":
        cmd += ["--snapshot", "recovery"]
    return subprocess.Popen(cmd, env=env, stdout=open(out.parent / f"{out.name}.log", "w"), stderr=subprocess.STDOUT)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", default=str(Path.home() / "vmlab"))
    ap.add_argument("--lanes", default="uefi=2,bios=2", help="lanes per variant, e.g. uefi=3,bios=3")
    ap.add_argument("--only", help="comma list of scenarios (default: all in scenarios.json)")
    ap.add_argument("--mode", choices=["baseline", "recovery"], default="recovery")
    ap.add_argument("--skip-prepare", action="store_true", help="lanes already have a current 'recovery' snapshot")
    a = ap.parse_args()
    root = Path(a.root).expanduser()
    shared = root / "shared"
    scs = [s["name"] for s in json.loads((HERE / "scenarios.json").read_text())["scenarios"]]
    if a.only:
        scs = [s for s in scs if s in a.only.split(",")]
    lanes = []
    for part in a.lanes.split(","):
        var, _, n = part.partition("=")
        lanes += [(var, i) for i in range(int(n or 1))]
    run_id = time.strftime("%Y%m%d-%H%M%S")
    outdir = root / "results" / run_id
    outdir.mkdir(parents=True, exist_ok=True)
    # every scenario on every variant that has a lane; round-robin within a variant
    plan = {lane: [] for lane in lanes}
    for var in sorted({v for v, _ in lanes}):
        mine = [ln for ln in lanes if ln[0] == var]
        for i, sc in enumerate(scs):
            plan[mine[i % len(mine)]].append(sc)
    if not a.skip_prepare and a.mode == "recovery":
        log(f"preparing {len(lanes)} lanes in parallel")
        procs = {}
        for var, i in lanes:
            home = root / f"lane-{var}-{i}"
            procs[(var, i)] = subprocess.Popen(
                [sys.executable, __file__, "_prepare", str(home), str(shared), var],
                stdout=open(outdir / f"prepare-{var}-{i}.log", "w"), stderr=subprocess.STDOUT)
        bad = [ln for ln, p in procs.items() if p.wait() != 0]
        if bad:
            sys.exit(f"lanes failed to prepare: {bad} (see {outdir}/prepare-*.log)")
    log(f"running {sum(len(v) for v in plan.values())} scenario runs on {len(lanes)} lanes -> {outdir}")
    procs = {}
    for (var, i), names in plan.items():
        if names:
            link_shared(root / f"lane-{var}-{i}", shared)  # baseline runs skip prepare; the runner creates the VMs
            procs[(var, i)] = lane_run(root / f"lane-{var}-{i}", var, names, outdir / f"lane-{var}-{i}", a.mode)
    for ln, p in procs.items():
        p.wait()
        log(f"lane {ln[0]}-{ln[1]} done (exit {p.returncode})")
    lines = []
    for (var, i) in procs:
        f = outdir / f"lane-{var}-{i}" / "summary.json"
        for r in (json.loads(f.read_text()) if f.exists() else []):
            lines.append(f"{r['scenario']:36} {r['variant']:5} {verdict(r)}  "
                         f"{r.get('final_stage') or '':18} first-ssh={(r.get('probes_first_true_s') or {}).get('host_ssh')}"
                         f"  total={r.get('total_seconds')}s" + (f"  error={r['error']}" if r.get("error") else ""))
    (outdir / "summary.txt").write_text("\n".join(sorted(lines)) + "\n")
    print("\n".join(sorted(lines)))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "_prepare":
        prepare(Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4])
    else:
        main()
