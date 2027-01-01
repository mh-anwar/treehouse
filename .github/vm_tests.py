#!/usr/bin/env python3
"""Which NixOS VM tests a change needs (.github/workflows/checks.yml).

    git diff --name-only BASE HEAD | python3 .github/vm_tests.py      a JSON list, for a pull request
    python3 .github/vm_tests.py --all                                 every test CI runs, for the nightly release

A pull request runs the tests of what it touches; the unit suite runs for every change anyway (the lint job). Everything runs
on main before a nightly release is published, and a merge alone reaches no machine, so a break these rules miss is found
before any machine gets it. A file that fits no rule below runs nothing here; unlisted files in nix/ run everything."""
import fnmatch
import json
import sys

EVAL = ["eval-sample", "eval-converted-uefi"]        # a typical machine and a converted one evaluate and build
# accounts, keys and requests between machines: what every test with several machines is built on
FED = ["lib/sbcommon.py", "lib/sbfed.py", "lib/sbpower.py", "lib/sbadminsync.py", "lib/sbadminfed.py", "lib/sbadmincore.py",
       "lib/sbadminpower.py", "lib/sharedbox-admin"]
SETUP = ["install.sh", "nix/parts/core.nix"]         # what every machine does at its start: two tests that start some
TESTS = {
    "vm-rescue-image": ["nix/rescue-image.nix", "nix/parts/res*.nix", "nix/parts/recovery.nix", "share/recovery/*"],
    "vm-moved-drive": ["nix/tests/converted.nix", "nix/parts/converted.nix", "nix/parts/efi-fallback.nix", "nix/parts/recovery.nix",
                       "nix/tools/treehouse-efi-fallback", "nix/tools/treehouse-boot-order", "nix/tools/treehouse-switch"],
    # the unit suite again, on NixOS: for what differs there
    "vm-unit-suite": ["nix/tests/vm.nix", "nix/tools/*", "nix/tools.nix", "etc/*", "systemd/*", "bin/*", "lib/sbunits.py",
                      "lib/sbdistro.py", "lib/sharedbox-tools", "lib/sharedbox-tune", "lib/sharedbox-update", "tests/sbtestenv.py",
                      "tests/test_*nixos*.py", *SETUP],
    "vm-builders": ["nix/tests/builders.nix", "nix/parts/builders.nix", "lib/sbnixremote.py", "lib/sharedbox-nix-hook", *FED],
    "vm-backup": ["nix/tests/backup.nix", "lib/sharedbox-backup", "lib/sbbackupauto.py", "systemd/sharedbox-backup*",
                  "etc/sharedbox.conf", *FED, *SETUP],
    "vm-emergency": ["nix/tests/emergency.nix", "lib/sbemergency.py", "lib/sharedbox-recovery", "lib/sbrecovery.py", "lib/sbproblems.py",
                     "lib/sb*problems.py", "lib/sbtelegram.py", *FED],
    "vm-full-disk": ["nix/tests/full-disk.nix", "nix/parts/machine.nix", "lib/sbreserve.py", "lib/sbwarn.py", "lib/sharedbox-health",
                     "systemd/sharedbox-disk-freed.service", "systemd/sharedbox-health*", *FED, *SETUP],
    "vm-drives": ["nix/tests/drives.nix", "lib/sbdrives.py", "lib/sbclean.py", "lib/sharedbox-janitor", "lib/sbbackupauto.py",
                  "systemd/sharedbox-drives.*", *FED, *SETUP],
    "vm-first-start": ["nix/tests/first-start.nix", "nix/parts/first-start.nix", "lib/treehouse-screen", "lib/sbconsole.py"],
    "vm-installer-join": ["nix/tests/joining.nix", "nix/tools/treehouse-install", "nix/tools/treehouse-setup",
                          "nix/tools/treehouse-stick", "lib/sbjoin.py", "lib/sbadminjoin.py", *FED, *SETUP],
    "vm-joining": ["nix/tests/joining.nix", "lib/sbjoin.py", "lib/sbadminjoin.py", "lib/sbadminowner.py", "lib/sbboxfed.py",
                   "lib/sbuptime.py",
                   "systemd/sharedbox-join.*", "systemd/sharedbox-fed.*", *FED],
    "vm-standby": ["nix/tests/standby.nix", "lib/sbcopysetup.py", "lib/sbt3snapshot.py", "lib/sbt3standby.py", "lib/sbt3refresh.py", "lib/sbboxsuccessor.py"],
    "vm-workspaces": ["nix/tests/workspaces.nix", "lib/sbworkspace.py", "lib/sbmulti.py"],
    "vm-screen": ["nix/tests/screen.nix", "lib/sbscreen*.py", "lib/sbagentcheck.py"],
    "vm-container-ports": ["nix/tests/vm.nix", "nix/parts/firewall.nix", "nix/parts/devbox.nix", "nix/rootless-docker.sh"],
}
EVALUATED = ["nix/*", "flake.*", "install.sh"]
KNOWN_NIX = {p for ps in TESTS.values() for p in ps if p.startswith("nix/")} | {"nix/installer-image.nix", "nix/tests/uefi-vm.sh",
             "nix/tests/fresh-image.nix", "nix/tests/default.nix", "nix/tests/browser*", "nix/tests/install-vm.py"}
EVERYTHING = ["flake.*", ".github/vm_tests.py", ".github/workflows/checks.yml"]


def hit(path, patterns):
    return any(fnmatch.fnmatchcase(path, p) for p in patterns)


def needed(paths):
    if any(hit(p, EVERYTHING) or p.startswith("nix/") and not hit(p, KNOWN_NIX) for p in paths):
        return [*EVAL, *TESTS]
    out = EVAL[:] if any(hit(p, EVALUATED) for p in paths) else []
    return out + [t for t, patterns in TESTS.items() if any(hit(p, patterns) for p in paths)]


if __name__ == "__main__":
    print(json.dumps([*EVAL, *TESTS] if sys.argv[1:] == ["--all"] else needed(sys.stdin.read().split())))
