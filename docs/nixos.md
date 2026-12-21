# treehouse on NixOS

treehouse is a NixOS add-on. Someone installs NixOS, runs one command, and the machine becomes a treehouse
machine: the dashboard, `box`, T3 for every account, friends' accounts, federation with their other machines,
and a machine that fixes itself after a bad update, a missing disk, a hang or a broken network, without anyone
at the keyboard.

This file is the design: what the add-on is made of, what a person does, what treehouse works out by itself,
how it updates, and what the Debian/Ubuntu and Arch installs did that NixOS does differently or not at all.

Contents: [1 What the add-on is](#1-what-the-add-on-is) ·
[2 Setting up a machine](#2-setting-up-a-machine-one-command) ·
[3 The machine layer](#3-the-machine-layer-what-keeps-a-machine-reachable) ·
[4 treehouse itself on NixOS](#4-treehouse-itself-on-nixos) ·
[5 Configuration and runtime state](#5-declared-configuration-and-runtime-state) ·
[6 Updates](#6-updates) ·
[7 Moving an existing machine](#7-moving-an-existing-treehouse-machine-onto-nixos) ·
[8 What is gone](#8-what-the-debianubuntu-install-did-that-nixos-does-not) ·
[9 Tests](#9-tests) · [10 Limits](#10-known-limits)

---

## 1. What the add-on is

The treehouse repo is a flake:

| Output | What it is |
|---|---|
| `nixosModules.default` | Everything below. Importing it and setting `services.treehouse.enable = true` (the setup command does both) turns a NixOS machine into a treehouse machine. |
| `packages.<system>.treehouse` | treehouse's code (`lib/`, `bin/`, `share/`, `systemd/`) as a package. |
| `packages.<system>.rescue` | The rescue system (kernel + initrd, runs from RAM) that every machine keeps on its EFI partition. |
| `apps.<system>.setup` | The one command that turns a fresh NixOS into a treehouse machine (section 2). |
| `apps.<system>.convert` | Moves a running Debian/Ubuntu treehouse machine onto NixOS in place, keeping all data, with the old system as the automatic fallback (section 7). |
| `checks.<system>.*` | NixOS VM tests (section 9). |

The module is split into parts that can each be turned off:

| Part (`services.treehouse.…`) | Default | What it does |
|---|---|---|
| core | on | The package, every treehouse service and timer, the service accounts, state folders, the compatibility paths treehouse's code and agents expect (section 4). |
| `recovery` | on | Boot counting with a health check, hardware watchdog, a deadline on every wait, kernel panic and lockup reboots, SSH during early boot (section 3.1). |
| `rescue` | on | A rescue system on the EFI partition, picked by the boot loader when every version is broken, or for one boot by an agent (3.2). |
| `firewall` | on | Deny by default; everything over Tailscale; SSH from the local network as a fallback (3.3). |
| `network` | wired machines: on | DHCP on every wired port, fixed link-local addresses, Tailscale (3.4). Off on Wi-Fi-only machines, where the person's own network setup stays in charge. |
| `memory` | on | earlyoom, systemd-oomd, zswap and a swap file, the sysctls treehouse tunes on other distros (3.5). |
| `devbox` | on | Prebuilt binaries run (nix-ld), `#!/bin/bash`-style scripts run (envfs), the toolchain agents expect (3.6). |
| `machine` | on | SSH keys-only, time sync, SMART, firmware updates, a bounded journal, Nix settings, store cleanup that always keeps the last versions (3.7). |

Nothing in the module names a person, a machine, a network or a key. Everything specific to one machine is in
one generated file on that machine (section 5).

## 2. Setting up a machine (one command)

**The person:** installs NixOS with the normal installer (UEFI, a wired cable if the machine has a port), then
in a terminal on that machine, or over SSH:

    sudo nix --extra-experimental-features 'nix-command flakes' run github:mh-anwar/treehouse#setup

and later clicks one Tailscale sign-in link. That's all. An agent can run the same command over SSH.

**What setup does**, printing each step in plain words and changing nothing until the checks pass:

1. **Checks.** NixOS 26.11 or newer; UEFI with systemd-boot (the NixOS installer's default on UEFI). On a BIOS
   or GRUB machine it explains that recovery features need UEFI and continues with recovery's boot counting
   and rescue entry off. Enough free space on the EFI partition (below). A network connection.
2. **Works out the machine**, read-only:
   - who owns it: the account that ran `sudo` (the owner), and the SSH keys in that account's
     `~/.ssh/authorized_keys` (they also open the rescue system and early-boot SSH);
   - the EFI partition's size, which decides how many old versions the boot menu keeps
     (`recovery.generations`: 10 on 1 GB or more, fewer on smaller ones, the rescue entry always fits);
   - other disks that hold a filesystem and aren't mounted: listed, and mounted at `/data`, `/data2`, ... by
     UUID with `nofail` and a 30 s timeout, so a missing disk can never stop a boot. Never formatted;
   - wired ports and whether one has a link: if yes, treehouse's network part runs the wired side (any port,
     any NIC); Wi-Fi stays with whatever the person set up in the installer (NetworkManager);
   - the hardware watchdog (every common one is loaded; systemd uses whichever exists);
   - CPU vendor (microcode), RAM (swap size), whether the owner has passwordless `sudo` already;
   - firmware settings that keep a machine reachable (power on after power loss, Wake-on-LAN): reported by
     `box tune` and set where the firmware allows it from Linux, as today.
3. **Writes three files** into `/etc/nixos` and keeps the person's own `configuration.nix` and
   `hardware-configuration.nix` as they were:
   - `flake.nix`: imports their two files, the treehouse module and `treehouse.nix`. If `/etc/nixos` already is
     a flake, setup doesn't touch it and prints the three lines to add instead.
   - `treehouse.nix`: this machine's facts and choices (owner, keys, data disks, EFI size, wired or not,
     settings). Plain Nix, commented, safe to edit by hand or by an agent.
   - `flake.lock`: treehouse at the newest stable release; nixpkgs follows treehouse's own pinned nixpkgs, so
     every release is a tested pair of NixOS and treehouse.
4. **Makes the early-boot SSH key** (`/var/lib/treehouse/initrd/ssh_host_ed25519_key`), its own key because it
   ends up on the unencrypted EFI partition.
5. **Switches** with `treehouse-switch` (section 6): the new version is checked for up to 5 minutes (SSH
   answering, network working) and switched back by itself if it fails.
6. **Tailscale**: `tailscale up` prints a sign-in link; setup shows it and waits. The person clicks it. If the
   machine is already signed in, nothing happens.
7. **treehouse's first start** (`treehouse-setup.service`, the part of `install.sh` that sets up state): the
   config file, folders, federation key, the owner as admin, agent rules. The coding agents and their
   toolchains download in the background (`sharedbox-tools install`).
8. Prints the dashboard address and the next step: `box invite` for friends, `box machines join` for another
   machine.

**Joining machines to each other** uses treehouse's existing federation: machines list each other in `BOXES`,
pin each other's signing key on first contact over Tailscale, and mirror accounts with the same uid. Setup on a
second machine asks for nothing new: `setup --join NAME` (NAME: the main machine's Tailscale name) sets
`BOX_ROLE=secondary` and `BOXES` here, and asks NAME over Tailscale to add this machine to its own `BOXES`
(`box machines join` on an existing machine does the same). Both sides must be on the same tailnet, which is
the existing rule.

## 3. The machine layer (what keeps a machine reachable)

The rule: every failure ends in a working machine or in a reboot into something that works. Never in a machine
waiting for a keyboard.

### 3.1 Boot, rollback and deadlines (`recovery`)

| Mechanism | Setting | Catches |
|---|---|---|
| Boot counting (systemd-boot) | 3 tries per new version; the menu editor off | A new version that never proves healthy; the newest good one boots instead |
| Health gate (`treehouse-health-gate`) | Healthy = sshd listening **and** (Tailscale online **or** the default gateway answers). Up to 10 min | Defines "this version is good". An internet outage alone can't roll back a good version; a version with dead networking is never blessed |
| Trial reboot | A trial boot that fails the gate reboots; a blessed one never does | Bad versions use up their tries by themselves |
| Gate deadline | Trial boot: reboot if the gate hasn't started after 20 min | A unit that hangs forever before the system is up |
| Early-boot deadline | The initrd must hand over within 20 min | Anything stuck before the real system starts |
| Device waits | `systemd.default_device_timeout_sec=60`, also in the initrd | A disk that isn't there any more (the classic "waits forever for an old disk" boot) |
| Emergency shells | 10 min for a person, then reboot | A boot that drops to an emergency shell |
| Hardware watchdog | Armed by systemd in the initrd and the system (60 s; 10 min during shutdown) | Any hang after the initrd starts, including a shutdown that never ends |
| Kernel | `panic=10`, panic on oops, soft and hard lockups panic; hung tasks only log | Panics and lockups from the first second of boot |
| PID 1 crash | `systemd.crash_action=reboot` | systemd itself crashing |
| Crash logs | efi-pstore + systemd-pstore | The last kernel messages are readable after the reboot |
| Early-boot SSH | Port 2222, its own host key, the owner's keys; DHCP and a fixed link-local address; every common wired NIC driver in the initrd | Fixing a boot problem over the local network |

Nothing here needs a per-machine value: the gateway is read from the routing table at the time of the check,
the NIC drivers are all included, the watchdog drivers are all loaded.

### 3.2 Rescue system (`rescue`)

A small NixOS that runs from RAM: SSH as root with the owner's keys, DHCP on every wired port, the watchdog,
disk and restore tools. It sits on the EFI partition as the last boot entry:
- named and sorted so that **systemd-boot picks it by itself** when every version has used up its tries;
- picked for one boot from any stage that answers SSH: `bootctl set-oneshot treehouse-rescue.conf && reboot`
  (wrapped as `box rescue`, owner only);
- the keys it accepts are read **from the EFI partition at boot** (`/treehouse/authorized_keys`, public keys
  only), rewritten on every switch and whenever the owner's `authorized_keys` changes. So the rescue image is
  the same for every machine and never needs a rebuild when a key is added;
- it reboots itself after 30 minutes unless someone signs in (`touch /run/treehouse-claimed`), so a rescue
  boot that nobody needed (a false alarm) ends in the normal boot again.

### 3.3 Firewall (`firewall`)

nftables, default deny inbound. Allowed: everything on `tailscale0`; Tailscale's UDP port; SSH (22, and 2222
in early boot) from private address ranges (10/8, 172.16/12, 192.168/16) and IPv6 link-local and unique-local.
`firewall.lanSshFrom` narrows that list. SSH is keys only everywhere, root included. Nothing else from outside:
the dashboard and T3 listen on the Tailscale address only, as on other distros.

### 3.4 Network (`network`)

On a wired machine: systemd-networkd, DHCP on **every** ethernet port (a replaced or renamed NIC still gets
online), IPv6 link-local from the MAC (a predictable `fe80::` address peers can reach with no DHCP, router or
DNS, in every stage: initrd, rescue, system), Tailscale on. The DHCP client id comes from the machine-id, so the
router keeps giving the same address. On a Wi-Fi-only machine the part is off: the installer's NetworkManager
stays in charge, and Tailscale is still on.

### 3.5 Memory (`memory`)

The same numbers `sharedbox-tune` applies elsewhere, as NixOS options: earlyoom with treehouse's prefer/avoid
lists, systemd-oomd at 80 % pressure for 30 s on every user manager, zswap in front of a swap file (size from
RAM), `vm.min_free_kbytes`, watermark and inotify sysctls, nofile limits. sshd and tailscaled are kept away from
both OOM killers.

### 3.6 Dev tools (`devbox`)

- **nix-ld** with a broad set of libraries: downloaded binaries run (node, the agents' native binaries, T3,
  uv's Pythons, rustup toolchains, bun, Playwright's Chromium, npm and pip packages with native parts).
- **envfs**: `#!/bin/bash`, `#!/usr/bin/python3` and treehouse's fixed `PATH=/usr/local/bin:/usr/bin:/bin`
  resolve, with a fixed fallback folder so updates never remount `/usr/bin`.
- A toolchain in the system: Node, pnpm, bun, Python, uv, pipx, Go, rustup, a JDK, gcc/clang/make/cmake, git,
  gh, ripgrep, fd, jq, yq, sqlite, duckdb, tmux, ffmpeg, ImageMagick, Chromium, xvfb, biome, oxlint, ruff,
  ast-grep, actionlint, typos, restic.
- Docker (rootful, as treehouse uses it on other distros; `docker` group for the owner).
- Compiling C against system libraries needs `nix-shell -p <lib>`; prebuilt wheels and npm binaries don't.

### 3.7 The rest (`machine`)

sshd keys-only with treehouse's session limits, chrony, smartd (not in VMs), fwupd, a 2 GB journal, flakes on,
and store cleanup that keeps the last N system versions by count (never by age: an age rule deletes the only
good fallback of a machine nobody changed for a while).

## 4. treehouse itself on NixOS

**Files.** The package holds treehouse's code. A stable path points at the current version's copy:
`/usr/lib/sharedbox` and `/usr/share/sharedbox` are symlinks into the store, swapped atomically on every
switch (and back again on a rollback or when an older version boots). Every path treehouse's code, its units
and agents' habits use keeps working, and the code on disk always matches the running system version. `box`,
`sharedbox-admin` and the other commands are on PATH as before.

**Units are declared in Nix.** The unit files come from the package (`systemd/`), and the module decides which
start at boot. Units that are on or off depending on a runtime setting (the backup timer when a backup target
is set, the public site when it's configured, the Telegram bot once it has a token, net-guard, the update timer)
are switched by treehouse at runtime with a drop-in in `/etc/systemd/system.attached`, the one systemd unit
folder NixOS leaves alone (`lib/sbunits.py`). The two timers whose schedule is a setting (scheduled reboots,
the weekly report) are written there too. Per-account slice limits, written when an account is made, also go
there.

**`treehouse-setup.service`** runs at boot and after every switch that changes treehouse: `install.sh
--state-only`, i.e. the part of the installer that isn't files or packages: the config file and its
migrations, state folders, federation key, agent launchers, slice limits, which runtime units are on, backups,
`sharedbox-tune apply`, the agent rules refresh. The same code runs on every distro, so a fix lands everywhere.

**Accounts made at runtime survive rebuilds.** Users stay mutable (`useradd` from invites and federation
works). Two NixOS behaviours that would break them are handled: linger is left alone (`users.manageLingering =
false`), and subordinate uid/gid ranges of runtime accounts are saved and merged back after every switch. New
accounts get the real bash path (`/run/current-system/sw/bin/bash`; sshd refuses envfs's `/bin/bash`). The
treehouse service accounts and groups have fixed ids (same on every machine, so restored and synced files keep
their owners): `sharedbox` 999/983, `sbshared` 995/982, `friends` 1001, `ssh-users` 1002, owner 1000, friends
from 2000.

**PATH.** `/usr/local/bin` first, as elsewhere (treehouse's shims and the agents), for login shells, for every
system unit that doesn't set its own, and for every account's user manager (their T3 and what it starts).

**Agents and their toolchains** still come from `sharedbox-tools` into `/opt/sharedbox` with shims in
`/usr/local/bin`: agents update nightly, much faster than any NixOS release. Its apt lists are skipped; the
devbox part provides those tools instead.

**What changes inside treehouse's code** (all of it keeps working on Debian/Ubuntu and Arch):
- `sbdistro`: a `nixos` family. No package installs; "reboot needed" from the booted vs current system; a
  running `nixos-rebuild`/`switch-to-configuration` counts as "the package manager is busy".
- `sbunits`: unit folder and drop-in enabling where `/etc/systemd/system` is read-only.
- `sbcommon.load_config`: reads the declared settings file after `sharedbox.conf` (section 5).
- `sharedbox-update`: on NixOS, updating means a new flake lock and `treehouse-switch` (section 6).
- `install.sh --state-only`; on NixOS a plain `install.sh` refuses and points at this file.
- Package requests (`box request install`): on NixOS an approved package is added to
  `services.treehouse.packages` (a list in `/etc/nixos/treehouse-packages.json`) and applied with
  `treehouse-switch`, with the same deny list as on Debian.

## 5. Declared configuration and runtime state

| What | Where it lives | Who changes it |
|---|---|---|
| The OS, the machine layer, which treehouse units exist | `/etc/nixos/*.nix` + the treehouse module | `nixos-rebuild`/`treehouse-switch`, setup, an agent editing `treehouse.nix` |
| This machine's facts (owner, keys, data disks, EFI size, wired) | `/etc/nixos/treehouse.nix` | setup writes it; later edits by hand or agent |
| treehouse settings set in Nix | `services.treehouse.settings` -> `/etc/sharedbox/sharedbox.nix.conf` | Nix only. These keys **win** over `sharedbox.conf` and the dashboard shows them as set by the system configuration, read-only |
| Every other treehouse setting | `/etc/sharedbox/sharedbox.conf` | the dashboard, `box` commands, as before |
| Friends' accounts, their homes, linger, subuids | `/etc/passwd` etc. (mutable), `/home`, `/var/lib/systemd/linger` | treehouse at runtime (invites, federation) |
| treehouse state | `/var/lib/sharedbox`, `/etc/sharedbox` (secrets, fed keys), `/srv` | treehouse |
| Agents and toolchains | `/opt/sharedbox`, `/usr/local/bin` shims | `sharedbox-tools` |
| Extra system packages | `/etc/nixos/treehouse-packages.json` | package requests, an agent |

A setting is in exactly one place: if `settings` declares a key, `set_config` refuses to write it and says
where it comes from. Nothing declared is ever copied into `sharedbox.conf`, so removing a key from Nix hands it
back to the dashboard with its old runtime value.

## 6. Updates

**One command for every change:** `treehouse-switch` (setup, updates, package requests, an agent's edit):
1. builds the new system; a build failure changes nothing;
2. remembers the running version and switches;
3. checks for up to 5 minutes: SSH answering, Tailscale online or the gateway answering, the dashboard
   answering. If any of it fails, it switches back to the remembered version by itself and records the failed
   one (so an automatic update doesn't retry it);
4. boot counting covers what only breaks at the next boot: a new version's boot entry has 3 tries.

Steps 2-3 run as their own systemd unit, so a switch that cuts the SSH session of whoever started it still
finishes or rolls back.

**Automatic updates** (`sharedbox-autoupdate.timer`, nightly, `AUTO_UPDATE`): `sharedbox-update --auto` on NixOS
moves the `treehouse` input of `/etc/nixos/flake.lock` to the newest stable release tag (`UPDATE_FOLLOW=nightly`:
the newest pre-release), and runs `treehouse-switch`. Only forward, as before. nixpkgs follows the release's own
lock, so NixOS security updates arrive with treehouse releases (CI moves treehouse's nixpkgs lock weekly and
runs the VM tests on it). An update that needs a reboot (new kernel or systemd) gets it at the next
`REBOOT_TIME`, through the existing wait-for-agents path.

The dashboard's "Update treehouse" button and `box friends update` run the same path.

## 7. Moving an existing treehouse machine onto NixOS

For a machine that runs treehouse on Debian/Ubuntu today. Nothing is wiped, nothing is copied off and back,
and until the new system has proven itself the old one stays the default:

1. **Backup** first (to another machine; `sharedbox-backup` or rsync), verified.
2. **Prepare, while the old system runs:** `nix run github:mh-anwar/treehouse#convert` builds the machine's
   NixOS into a folder on the existing root filesystem (`/nixos`), copies the identity (SSH host keys,
   machine-id, account lines for the owner and friends with their uids, linger, subuids), and puts systemd-boot,
   the NixOS entries and the rescue entry on the existing EFI partition. The firmware's boot order is not
   changed: the old system's boot loader stays first.
3. **Hardware checks, each returning to the old system by itself:**
   - the firmware boots the new loader once (`BootNext`) and it chain-loads the old system: proves the
     firmware honours one-time boots and systemd-boot runs on it;
   - one-time boot into the rescue system (RAM only): proves the NixOS kernel, NIC, disk and watchdog on this
     hardware; it reboots into the old system after 30 minutes unless claimed.
4. **Trial:** one-time boot into NixOS. Its root is the `/nixos` folder of the same filesystem
   (`X-mount.subdir`); homes, `/srv`, treehouse's state and config, `/opt/sharedbox` and Tailscale's state are
   the old system's own folders, bind-mounted. Same Tailscale identity, same SSH host keys, same T3 data and
   ports, so links keep working with no re-pairing. Any failure, hang or reboot during the trial lands in the
   old system, because the one-time boot is used up.
5. **Promote:** when every check passes, systemd-boot goes first in the firmware boot order. The old system
   stays a boot entry ("previous system") until someone removes it; its files sit under `/old-os` and can be
   deleted later to get the space back.

The layout after converting (root in a folder, data bind-mounted) is generated into `treehouse.nix`
(`services.treehouse.converted`), so nothing about it is hand-written per machine.

## 8. What the Debian/Ubuntu install did that NixOS does not

| On Debian/Ubuntu | On NixOS |
|---|---|
| `install.sh` copies files and writes units | The package and the module; `install.sh --state-only` for state |
| Self-update: `git archive` of a checkout + `install.sh` | Flake input bump + `treehouse-switch` with automatic rollback |
| apt package installs (`sharedbox-tools` apt lists, package requests, smartmontools, restic, oomd) | Nix: the devbox part, `treehouse-packages.json` for requests |
| unattended-upgrades, apt timers moved to the night | NixOS updates arrive with treehouse releases |
| netplan (wired any-port file), ufw | networkd and nftables in the module |
| Wi-Fi moved to treehouse's any-dongle networkd config (`wifi-setup`) | Left to the person's NetworkManager; net-guard's Wi-Fi standby is off |
| sysctl.d, modules-load.d, udev rules, limits.d, sshd drop-ins written at install | NixOS options in the module (`sharedbox-tune` reports them, doesn't write them) |
| GRUB recovery entries, initramfs checks (`sharedbox-recovery` on Ubuntu) | systemd-boot counting, per-version initrds, the rescue entry |
| `/etc/cron.allow` limits | NixOS has no cron by default; `services.cron` stays off |

## 9. Tests

`nix flake check` runs NixOS VM tests (QEMU q35 has the same Intel TCO watchdog as real machines):

| Test | Proves |
|---|---|
| `setup` | A fresh NixOS VM + the setup command (no network: Tailscale skipped) -> dashboard answers, `box` works, a friend account made with `box invite` keeps its uid/linger/subuid across a switch and a reboot, that friend's T3 starts and answers, `install.sh --state-only` is idempotent |
| `federation` | Two VMs on one network join (`setup --join`) and mirror a friend account with the same uid |
| `recovery-basics` | Boot blessed, watchdog armed, firewall (LAN SSH yes, other ports no, passwords no), kernel panic reboots, frozen PID 1 -> watchdog reset |
| `recovery-unreachable` | A version that can't reach its gateway reboots itself 3 times, then the last good one boots and is blessed |
| `recovery-missing-disk` | A version whose initrd waits for a missing disk reboots and falls back |
| `recovery-hang` | A unit that hangs before boot finishes -> deadline -> reboot -> fallback |
| `recovery-all-bad` | Every version bad -> the rescue entry boots by itself -> fixed from inside -> back on the good version |
| `recovery-initrd-ssh` | SSH into the initrd during a held boot |
| `switch-rollback` | `treehouse-switch` to a version that cuts the network: switched back by itself |
| `convert` | An Ubuntu-like VM with treehouse data is converted: one-time boots return to the old system; the trial NixOS sees the same homes, host keys and accounts; promote |

Unit tests for the Python changes run with the rest (`tests/test_distro_nixos.py`, `tests/test_units_nixos.py`,
`tests/test_nixos_config.py`).

## 10. Known limits

- A kernel that hangs silently in its first seconds, before the initrd arms the watchdog, can't be reset by
  software. That window exists on every boot of every distro; lockup detectors and `panic=10` cover the
  usual causes. Firmware that keeps the watchdog running across a warm reset closes it; `box tune` reports
  whether this machine's does once it has been measured.
- A machine frozen so hard that the watchdog chip also fails, a dead disk or power supply, and a power cut on
  firmware not set to power on again need hardware (a smart plug) or a person.
- Recovery's boot counting and rescue entry need UEFI with systemd-boot.
- Wi-Fi-only machines: no early-boot SSH (no Wi-Fi in the initrd) and no network rescue.
- Compiling against system C libraries needs `nix-shell -p`.
