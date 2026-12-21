#!/usr/bin/env python3
"""Install treehouse's remote recovery once into the lab VMs (both target variants and the peer), give each the
others' recovery keys, restart each once so the snapshot is a steady installed system (boot-ok ran, GRUB's attempt
count cleared), shut them down cleanly and snapshot that state as 'recovery'. Scenarios then start from it with
`run_recovery_tests.py --snapshot recovery` instead of a fresh install per scenario. Re-run after changing the
recovery code.

    ./make_recovery_snapshot.py [--tag recovery] [VM...]      (default: oakbox birchbox aspenbox)
"""
import subprocess
import sys

import vmlab

VARIANTS = {"oakbox": "uefi", "birchbox": "uefi", "aspenbox": "bios"}


def main():
    args = sys.argv[1:]
    tag = "recovery"
    if "--tag" in args:
        tag = args[args.index("--tag") + 1]
        args = [a for i, a in enumerate(args) if a != "--tag" and (i == 0 or args[i - 1] != "--tag")]
    names = args or list(VARIANTS)
    for n in names:
        if vmlab.is_running(n):
            vmlab.stop(n, hard=True)
        vmlab.restore(n, "clean")
        vmlab.start(n)
    for n in names:
        r = vmlab.wait_boot(n, timeout=300)
        if not r["ok"]:
            sys.exit(f"{n} didn't boot from clean: {r}")
        vmlab.refresh_hosts(n)
    for n in names:  # boot speed-ups that don't touch what's tested (GRUB, initramfs, watchdog, ssh, network)
        vmlab.ssh(n, "sudo sh -s", check=False, timeout=120,
                  input=(vmlab.HERE / "guest" / "speedup.sh").read_text())
    r = subprocess.run([sys.executable, str(vmlab.HERE / "setup_recovery.py"), *names])
    if r.returncode:
        sys.exit("install failed")
    for n in names:  # one restart: proves the installed system boots, and leaves boot-ok's state behind
        vmlab.ssh(n, "sudo systemctl reboot", check=False, timeout=20)
    for n in names:
        r = vmlab.wait_boot(n, timeout=400)
        if not r["ok"]:
            sys.exit(f"{n} didn't come back after the install: {r}")
        out = vmlab.ssh(n, "sudo /usr/lib/sharedbox/sharedbox-recovery heal >/dev/null 2>&1; "  # a known-good config
                           "sudo grub-editenv /boot/grub/grubenv list; "
                           "until [ -e /run/treehouse-boot-ok ]; do sleep 2; done; echo boot-ok; "
                           "sudo /usr/lib/sharedbox/sharedbox-recovery status | head -3", check=False, timeout=300)
        print(f"--- {n}\n{out.stdout}")
    for n in names:
        vmlab.stop(n)
        vmlab.snapshot(n, tag)
    print(f"snapshot '{tag}' taken for {', '.join(names)}")


if __name__ == "__main__":
    main()
