#!/usr/bin/env python3
"""vmlab setup hook: install treehouse's remote recovery into a target VM and its peer, and give each the other's
recovery key, host key and addresses the way the signed roster does on real machines (written straight into
/var/lib/sharedbox/fed/state.json: the lab has no Tailscale, so no federation).

    ./setup_recovery.py VM VM... [--repo REPO]

Each VM gets every other VM's recovery info. make_recovery_snapshot.py uses it once per code change; the runner's
--setup-cmd path ('setup_recovery.py {vm} {peer}') still works for a fresh install per scenario.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
VMLAB = os.path.join(HERE, "vmlab.py")


def vm(*args, check=True, capture=False):
    r = subprocess.run([sys.executable, VMLAB, *args], text=True, capture_output=capture)
    if check and r.returncode != 0:
        sys.exit(f"vmlab {' '.join(args[:3])} failed: {(r.stderr or '')[-800:]}")
    return r.stdout if capture else r.returncode


def main():
    args = sys.argv[1:]
    repo = os.path.dirname(os.path.dirname(HERE))
    if "--repo" in args:
        repo = args[args.index("--repo") + 1]
        args = args[:args.index("--repo")] + args[args.index("--repo") + 2:]
    names = [a for a in args if not os.path.isdir(a)]  # a trailing repo path (old calling form) is skipped
    repo = next((a for a in args if os.path.isdir(a)), repo)
    # made-up Tailscale addresses: BOXES needs one per machine; nothing answers there, like Tailscale being down
    boxes = " ".join(f"{n}=100.64.0.{10 + i}" for i, n in enumerate(sorted(names)))
    for n in names:
        vm("push", n, repo, "/opt/sharedbox")
        vm("ssh", n, "sudo", "sh", "/opt/sharedbox/tests/vm/guest/install-recovery.sh", "/opt/sharedbox",
           f"'{boxes}'")
    info = {n: json.loads(vm("ssh", n, "sudo", "cat", "/var/lib/sharedbox/recovery/info.json", capture=True))
            for n in names}
    for n in names:
        state = {"serial": {}, "docs": {o: {"box": o, "recovery": info[o]} for o in names if o != n},
                 "applied": {}, "linked": {}, "log": []}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(state, f)
        vm("scp", n, f.name, ":/tmp/vmlab-fed-state.json")
        os.unlink(f.name)
        vm("ssh", n, "sudo", "install", "-D", "-m", "600", "/tmp/vmlab-fed-state.json",
           "/var/lib/sharedbox/fed/state.json")
        vm("ssh", n, "sudo", "/usr/lib/sharedbox/sharedbox-recovery", "heal")
    print(f"recovery installed on {', '.join(names)}; keys exchanged")


if __name__ == "__main__":
    main()
