# treehouse on NixOS

treehouse is a NixOS add-on. Someone installs NixOS, runs one command, and the machine becomes a treehouse
machine: the dashboard, `box`, T3 for every account, friends' accounts, federation with their other machines,
and a machine that fixes itself after a bad update, a missing disk, a hang or a broken network, without anyone
at the keyboard.

This file is the design: what the add-on is made of, what a person does, what treehouse works out by itself,
how it updates, how an existing Debian/Ubuntu machine moves over, and what the other distros did that NixOS
does differently or not at all.

Contents: [1 What the add-on is](#1-what-the-add-on-is) ·
[2 Setting up a machine](#2-setting-up-a-machine-one-command) ·
[3 The machine layer](#3-the-machine-layer-what-keeps-a-machine-reachable) ·
[4 treehouse itself on NixOS](#4-treehouse-itself-on-nixos) ·
[5 Configuration and runtime state](#5-declared-configuration-and-runtime-state) ·
[6 Changes and updates](#6-changes-and-updates) ·
[7 Moving an existing machine](#7-moving-an-existing-treehouse-machine-onto-nixos) ·
[8 What is gone](#8-what-the-debianubuntu-install-did-that-nixos-does-not) ·
[9 Tests](#9-tests) · [10 Limits](#10-known-limits)

---

## 1. What the add-on is

The treehouse repo is a flake:

| Output | What it is |
|---|---|
| `nixosModules.default` | Everything below. Importing it and setting `services.treehouse.enable = true` (the setup command does both) turns a NixOS machine into a treehouse machine. |
| `packages.<system>.treehouse` | treehouse's code (`lib/`, `bin/`, `share/`, `systemd/`) as a package; scripts point at store paths. |
| `packages.<system>.rescue` | The rescue system (kernel + initrd, runs from RAM, ~340 MB) every machine keeps on its EFI partition. |
| `packages.<system>.setup` | `treehouse-setup`, `treehouse-switch`, `treehouse-convert`, `treehouse-remove-old`, `treehouse-stick` (also on every treehouse machine's PATH). |
| `packages.<system>.installer` | A USB stick that installs NixOS with treehouse on an empty drive (section 2.1). |
| `apps.<system>.setup` | The one command that turns a fresh NixOS into a treehouse machine (section 2). |
| `apps.<system>.convert` | Moves a running Debian/Ubuntu treehouse machine onto NixOS in place (section 7). |
| `checks.<system>.*` | An evaluation check and the NixOS VM tests (section 9). |

The module is split into parts that can each be turned off:

| Part (`services.treehouse.…`) | Default | What it does |
|---|---|---|
| core | on | The package, every treehouse service and timer, the service accounts, state folders, the paths treehouse's code and agents expect (section 4). |
| `recovery` | on | Boot counting with a health gate, the hardware watchdog, a deadline on every wait, panic and lockup reboots, SSH during early boot (3.1). |
| `rescue` | on | A rescue system on the EFI partition, picked by the boot loader when every version is broken, or for one boot on request (3.2). |
| `firewall` | on | Deny by default; everything over Tailscale; SSH from private networks as the fallback (3.3). |
| `network` | off; setup turns it on for wired machines | DHCP on every wired port, fixed link-local addresses (3.4). Tailscale is on either way. |
| `memory` | on | earlyoom, systemd-oomd, zswap and a swap file, the memory sysctls (3.5). |
| `devbox` | on | Prebuilt binaries run (nix-ld), `#!/bin/bash`-style scripts run (envfs), the usual toolchain, Docker (3.6). |
| `firstStart` | on | The login screen says how far the setup is, until everything is ready (2.2). |
| `nixBuilders` | on | Nix builds run on the linked machine with the most room, by themselves (3.8). Nothing without other machines in `BOXES`. |
| `machine` | on | SSH keys-only, time sync, SMART, firmware updates, a bounded journal, store cleanup that always keeps the last versions, data disks (3.7). |
| `converted` | off | The layout of a machine moved in place from another Linux (section 7). |

Nothing in the module names a person, a machine, a network or a key. Everything specific to one machine is in
one generated, commented file on that machine (`/etc/nixos/treehouse.nix`).

## 2. Setting up a machine (one command)

**The person** installs NixOS with the normal installer (UEFI, a wired cable if the machine has a port), then
runs, on that machine or over SSH:

    sudo nix --extra-experimental-features 'nix-command flakes' run github:mh-anwar/treehouse#setup

and clicks one Tailscale sign-in link. That's all. An agent can run the same command over SSH.

**What setup does**, printing each step in plain words and changing nothing until the checks pass:

1. **Checks.** It's NixOS, and not newer than the NixOS release this treehouse release is built and tested on
   (switching would downgrade it; setup refuses and says to use a newer release). UEFI with systemd-boot (the
   installer's default on UEFI); without it, boot counting and the rescue entry stay off and setup says so.
   `/etc/nixos/configuration.nix` exists.
2. **Works out the machine**, read-only:
   - the owner: the account that ran `sudo`; its uid (kept as it is) and the SSH keys in its
     `~/.ssh/authorized_keys`. Those keys also open the rescue system and early-boot SSH. With no key, SSH
     passwords stay allowed and setup says to add a key;
   - SSH sessions open right now: any from a public address stay allowed through the firewall (so setup over
     SSH to a rented server can't lock the person out), listed in `treehouse.nix` to remove once Tailscale works;
   - the EFI partition's size, which decides how many versions the boot menu keeps (10 on 900 MB or more;
     fewer on smaller ones, at least 2 plus the rescue system);
   - unmounted filesystems: only ones labelled `data*` (or named with `--data-disk UUID`) are mounted, at
     `/data`, `/data2`, ... by UUID with `nofail` and a 30 s timeout, never formatted. Others are listed and left
     alone: a spare disk may be another system, a hibernated Windows or a USB stick;
   - a wired port with a link: then treehouse's network part runs the wired side (any port, any NIC) and
     NetworkManager leaves ethernet alone; Wi-Fi stays with the person's NetworkManager;
   - RAM (swap size), whether the owner already has passwordless `sudo`.
3. **Writes** into `/etc/nixos`, keeping the person's own `configuration.nix` and `hardware-configuration.nix`:
   - `flake.nix`: imports their files, the treehouse module and `treehouse.nix`. If `/etc/nixos` already is a
     flake, setup doesn't touch it and prints the lines to add instead;
   - `treehouse.nix`: this machine's facts and choices, plain commented Nix, safe to edit by hand or by an agent;
   - `treehouse-packages.json`: extra system packages, `[]`.
   treehouse comes from its newest stable release; nixpkgs follows treehouse's own lock, so every release is a
   tested pair of NixOS and treehouse.
4. **Switches** with `treehouse-switch` (section 6): checked for up to 5 minutes, switched back by itself if the
   machine stops answering. The early-boot SSH key is made just before (a pre-switch check).
5. **Tailscale**: `tailscale up` prints a sign-in link; setup shows it and waits.
6. **treehouse's first start**: `treehouse-setup.service` (`install.sh --state-only`, section 4) sets up the
   config file, folders, federation key and agent rules; the coding agents and toolchains download in the
   background.
7. Prints the dashboard address and the next steps, then **restarts once** (`--no-reboot` skips it) so the new
   boot chain, watchdog and health gate are proven while the person is still around, not at the first
   unattended restart.

**Another machine** joins with a code: `box machines add NAME` on the main machine shows it, and
`setup --join-code-file FILE` here (`-` reads it from standard input) links this machine with all the others by itself
([joining.md](joining.md)). Without a code, `setup --join NAME` (NAME: the main machine's name on the tailnet) links to the main
machine only: after the Tailscale sign-in that writes `BOX_ROLE=secondary` and `BOXES` (names with their Tailscale addresses) into
`sharedbox.conf` here. The main machine adds the new one to its own `BOXES` (`box` on the main
machine, or its dashboard); from then on treehouse's existing federation takes over: each machine pins the
other's signing key on first contact over Tailscale and mirrors friends' accounts with the same uids. Same
tailnet, as before.

### 2.1 An empty drive: the USB installer (`installer`)

For a computer without NixOS, one USB stick does both. Making it is [usb-stick.md](usb-stick.md); this is how it
works. The computer needs UEFI, Secure Boot off, internet (cable or Wi-Fi) and a drive of 60 GB or more.

**One image for everyone.** Each release has `treehouse-installer.iso` (about 1.9 GB; in parts if it ever passes
GitHub's 2 GiB per file), its checksums, a description (`treehouse-installer.json`) and `treehouse-stick`. The image
holds no secret, no SSH host key and no machine identity. It has room for answers: `/treehouse-auto.json`, 64 KB,
empty. `treehouse-stick` finds that place in the image and fills it in while it writes the stick, so no program
besides Python is needed, and no copy with secrets is made on the way. `nix build .#installer` builds the image, `nix
run .#usb-auto -- --help` adds answers to it as a file.

**Writing it** (`nix/tools/treehouse-stick`, one file, standard library only): a drive counts only when it is on USB,
removable, writable, big enough and not in use by the running system. The go code is a checksum of the plan: the
stick's model, size and serial number, the answers and the image. Right before opening the drive all of it is compared
again. Only the opening needs an administrator, so nothing else runs as one: macOS' own `authopen` hands over the open
drive, on Linux a few lines as root do (through `sudo` or the desktop's password window) after unmounting it and with
`O_EXCL`; Windows can't hand over an open drive, there the writing process itself is the allowed one. The first 4 MB
are written last, after everything else was read back: a stick that was cut off, is broken or smaller than it claims
never starts.

**On the computer** `treehouse-install` starts on the screen by itself:

1. **Which drive.** With answers the installer takes the one they name (`--drive`), or the first verified blank
   disk (SATA by port number, then NVMe). It checks the entire unnamed disk, even when there is only one.
   When no drive qualifies, or the named one isn't there, nothing is erased and the screen says so. It
   shows for a minute what it will erase, compares model, size and serial number again and starts. Without answers it
   asks, all questions first, then the word ERASE. USB drives never count.
2. **The drive**: GPT, a 2 GB EFI partition, the rest ext4. Old LVM or RAID on that drive is let go first. No other
   drive is written to; filesystems labelled `data*` are mounted, as in setup.
3. **The system**: `/etc/nixos` as setup writes it (`treehouse.nix` comes from the same code), locked to the newest
   stable release, installed with `nixos-install`. There is no plain NixOS in between and no switch: the first start
   is already treehouse, and it has to pass the health gate like every new version.
4. **What moves over**: a Tailscale sign-in (the stick's own Tailscale is stopped first, so only one ever uses it) and
   the Wi-Fi network. A password goes only into `/etc/shadow`, never into `/etc/nixos`. With answers the account has
   none (SSH keys and Tailscale only).
5. **Afterwards** the answers on the stick are overwritten: the one-time key is used up and the Wi-Fi password is on
   the machine.

- What is missing (internet, a drive) it waits for; a failed installation is tried three times. `--join` needs a
  one-time Tailscale key; when that sign-in fails or a named machine is unknown, it stops before erasing anything.
- `--join-code-file` takes a code from `box machines add NAME --hours 24 --json`: the machine then joins all the others by itself at its
  first start. A code that isn't accepted stops the installation before anything is erased. Whoever holds such a stick can add a
  computer until the code is used or ends, so make it just before use; `box machines cancel NAME` ends it.
  Joining machines start with sign-ups closed until they receive the main machine's choices.
- A computer whose clock is years behind gets the time from the internet first (every certificate would look invalid),
  and keeps it.
- **A computer that already has treehouse** is started from its own drive, through the firmware's one-time start;
  nothing is erased. So a stick that was left in doesn't keep a machine from coming back after a restart. If the
  firmware comes back to the stick, that drive goes first in the boot order; if that doesn't help either, the screen
  asks to take the stick out, and it tries again every 10 minutes. A stick without answers does the same after a
  minute, unless somebody presses Enter to install again.

The drive starts in another computer too (3.1). A computer that started the stick the legacy way is told how to change
that, and nothing is written.

### 2.2 What the screen says (`firstStart`)

A new machine's own screen is the only thing a person has until it is reachable. The stick and the installed machine
show one state at a time from one table (`lib/sbconsole.py`, [screen-codes.md](screen-codes.md)): please wait, your
turn, something broke, ready, or ready but something is missing; whether anything was erased; and a fixed code to
photograph. The state is data first (`/run/treehouse/installer.json` on the stick, also one line of JSON per change on
the first serial port; `treehouse-screen --json` on the machine) and chosen from facts: exit codes, unit states,
Tailscale's status, `tools.json`. The screen shows only the table's sentences: no account, address, network name, key
or program output. Drives appear with the last 4 characters of their serial number.

On the installed machine `treehouse-first-start.service` writes the text into `/run/issue.d`, which the login prompt
shows above itself, and ends when everything is ready. Until the machine was ready once, it also starts the Tailscale
sign-in and shows its code; later it never does, so that nobody at the keyboard can take a machine that was signed out
into their own network. A restart that a treehouse program causes (the health gate, the network guard, updates, the
regular one) is announced there with its reason. A deadline that systemd or the watchdog enforces can't say anything
first. `services.treehouse.firstStart.enable = false` turns it off.

## 3. The machine layer (what keeps a machine reachable)

The rule: every failure ends in a working machine or in a reboot into something that works. Never in a machine
waiting for a keyboard.

### 3.1 Boot, rollback and deadlines (`recovery`)

| Mechanism | Setting | Catches |
|---|---|---|
| Boot counting (systemd-boot) | 3 tries per new version; the menu editor off | A new version that never proves healthy: the version that really started last boots instead |
| Health gate (`treehouse-health-gate`) | Healthy = sshd listening **and** (Tailscale online **or** the default gateway answers). Up to 10 min | What "this version is good" means. An internet outage alone can't roll back a good version; a version with dead networking is never blessed |
| Trial reboot | A trial boot that fails the gate reboots; a blessed one never does | Bad versions use up their tries by themselves |
| Last good version | The gate records the version it blessed as its own boot entry (`system-profiles/last-good`), outside the count of versions kept | Ten quick changes between restarts can never push the last version that really booted off the menu |
| Order after a failure (`treehouse-boot-order`, at every switch) | The new version has 3 tries; then the last good one. The versions installed in between without a restart stay in the menu without tries: picked by hand only. "Last good" is only ever a version that started; a wrong one is repaired before the menu is written | Hours of trying versions that never started, before the one that works |
| Gate deadline | Trial boot: reboot if the gate hasn't started after 20 min | A unit that hangs forever before the system is up |
| Early-boot deadline | The initrd must hand over within 20 min | Anything stuck before the real system starts |
| Device waits | `systemd.default_device_timeout_sec=60`, also in the initrd | A disk that isn't there any more (the classic "waits forever for an old disk" boot) |
| Emergency shells | 10 min for a person, then reboot | A boot that drops to an emergency shell |
| Hardware watchdog | Armed by systemd in the initrd and the system (60 s; 10 min during shutdown); every common watchdog driver loaded | Any hang after the initrd starts, including a shutdown that never ends |
| Drive in another PC (`treehouse-efi-fallback`) | systemd-boot also on the EFI removable path (`\EFI\BOOT\BOOTX64.EFI`), at every switch and every boot; a firmware entry for it created when missing, first in the boot order | A firmware with no boot entry for this drive (moved to another PC, NVRAM cleared or reset by a firmware update) starts NixOS's own menu, not an old loader |
| Kernel | `panic=10`, `softlockup_panic=1`, `nmi_watchdog=panic` on the command line (active from the first second); panic on oops; hung tasks only log | Panics and lockups, also before the watchdog is armed |
| PID 1 crash | `systemd.crash_action=reboot` | systemd itself crashing |
| Crash logs | efi-pstore + systemd-pstore | The last kernel messages, readable after the reboot |
| Early-boot SSH | Port 2222, its own host key, the owner account's keys; DHCP and a fixed link-local address; every common wired NIC driver | Fixing a boot problem over the local network |

**A drive moved to another PC** comes up on NixOS by itself. The new PC's firmware has no boot entry for it, so it
starts the removable path, which holds systemd-boot: the same menu, boot counting, health gate and fallbacks as
on the old PC. Behind the entry for systemd-boot there is a second one, for the copy on the removable path (made
unless the firmware lists the drive itself): a damaged first file starts the copy. Once NixOS is up, `treehouse-efi-fallback.service` creates the firmware entry ("treehouse NixOS",
`\EFI\systemd\systemd-boot*.efi` on this EFI partition) and puts it first; an existing entry is moved first
only when it is missing from the boot order or an entry for the old system's loader (`converted.previousLoader`)
is ahead of it. A `BootNext` is never touched. The copy is written next to the old file, read back from the disk
and only then renamed over it, so an interrupted write leaves either the old loader or the whole new one, and the
entry this machine boots by is never written. This runs only where NixOS owns the firmware's entries
(`boot.loader.efi.canTouchEfiVariables`; a machine moved in place: from `promote` on);
`recovery.efiFallback = false` turns it off.

Nothing here needs a per-machine value: the gateway is read from the routing table when the gate runs, all
common NIC and watchdog drivers are included. Early-boot SSH's keys: the declared `ownerKeys`, plus (when the
owner may become root anyway, `ownerPasswordlessSudo`) the owner account's own `authorized_keys`, copied into each new
initrd.

A kernel crash's last lines are kept in `/var/lib/systemd/pstore`: UEFI firmware stores them; on a machine without UEFI
2 MB of RAM do (`recovery.crashLogInRam`), if its firmware leaves the RAM alone during a restart. Full memory dumps
(kdump) are off: they reserve RAM all the time and boot a second kernel where a restart is wanted.

### 3.2 Rescue system (`rescue`)

A small NixOS that runs from RAM (~340 MB on the EFI partition): SSH as root, DHCP on every wired port,
**Tailscale with the machine's own identity** (its state file copied read-only from the disk into RAM, never
written back; only one of the two ever runs), the watchdog, disk tools, a firewall that lets SSH in only from
private networks and Tailscale. It sits on the EFI partition as boot entry `nixos-zz-rescue.conf`:
- its sort key puts it after every NixOS version, it has no boot counter (so it is never "bad"), and its name
  matches the loader's `default nixos-*`: **systemd-boot picks it by itself** only when every version has used
  up its tries;
- one boot on request: `treehouse-rescue-next-boot` (`bootctl set-oneshot nixos-zz-rescue.conf`), then restart;
- the keys it accepts are read **from the EFI partition at boot** (`/treehouse/authorized_keys`, public keys
  only, rewritten on every switch and whenever the keys change), so the image is the same for every machine;
- unless someone signs in and runs `touch /run/treehouse-claimed` within 30 minutes, it reboots. Before that, if
  it was booted because every version was bad, it gives the newest three one more try each (a network or disk
  that was down may be back); at most 3 times in a row, reset when a boot is blessed. So a temporary cause
  heals by itself, and a permanent one leaves a reachable rescue system.

### 3.3 Firewall (`firewall`)

nftables, default deny inbound. Allowed: everything on `tailscale0`; Tailscale's UDP port; SSH (22, and 2222 in
early boot) from private ranges (10/8, 172.16/12, 192.168/16, fe80::/10, fd00::/8), narrowed or extended with
`firewall.lanSshFrom`. SSH is keys only everywhere, root included. NixOS reloads only its own nftables tables
(`flushRuleset = false`), so Docker's and Tailscale's rules survive every switch. Docker publishes container
ports on `127.0.0.1` unless a person names an address, so `docker run -p` doesn't open a port to every network.
Some programs name every address themselves (the Supabase CLI), and a published port skips the input filter. So a
second table, `treehouse-containers`, lets new connections to published ports in from this machine and Tailscale only,
IPv4 and IPv6. `firewall.lanContainerPorts = [ 8123 ];` opens one to the private networks on purpose, and
`firewall.containerPorts = false;` turns the table off. A switch applies it without touching Docker or open
connections. An account's own Docker and `box serve` are ordinary programs: the first table covers them.
Other accounts on the machine reach published ports through `127.0.0.1` either way.

`treehouse-firewall-check` follows this table's input rules (never Tailscale's or Docker's) for a new SSH connection
from Tailscale, or from the local network where Tailscale is off. `treehouse-switch` and the health gate ask it: a
version whose firewall drops SSH there, or isn't loaded, counts as unreachable. With the firewall off in the
configuration, or when its rules can't be read, it says nothing against the version.

### 3.4 Network (`network`)

`network.wifi` adds treehouse's Wi-Fi for any dongle, the same pieces as on other distros: wpa_supplicant
starts on every Wi-Fi interface the moment it appears, with `/etc/sharedbox/wifi/wpa_supplicant.conf` (root-only,
never in the Nix store), and networkd gives it DHCP at a lower priority than a cable. A converted machine that
used it before keeps it.

On a wired machine: systemd-networkd, DHCP on **every** ethernet port (a replaced or renamed NIC still gets
online), an IPv6 link-local address from the MAC (a predictable `fe80::` address peers reach with no DHCP,
router or DNS, the same in every stage: initrd, rescue, system). NetworkManager, if the person uses it for
Wi-Fi, leaves ethernet alone. The initrd and rescue system ask DHCP with the MAC as client id, the system with
the machine-id's DUID: their IPv4 addresses can differ, so peers use the link-local address or Tailscale.

`network.tuneWired` (on by default, whoever runs the network) sets every wired port as it first appears, in the
initrd: UDP GRO forwarding (Tailscale's own advice), the largest buffers the port has, Energy-Efficient Ethernet
off, and the `fq` queue. After a switch the settings apply from the next restart, because larger buffers restart
the port. Only the first matching `.link` file counts: `networking.interfaces.NAME.wakeOnLan` makes one for that
port, which then needs these lines too. `box tune` shows what each port really has.

SSH between machines reuses one connection each (`/etc/ssh/ssh_config.d/60-sharedbox-mux.conf`, written from
`BOXES`; ssh reads that folder first). The connection runs in a unit of its own (`treehouse-ssh-*`, opened by
`bin/sharedbox-ssh-share`, closed after 10 idle minutes), so a session that ends doesn't cut off the others.

### 3.5 Memory (`memory`)

The numbers `sharedbox-tune` applies elsewhere, as NixOS options: earlyoom with treehouse's avoid list,
systemd-oomd at 80 % pressure for 30 s on every user manager, zswap in front of a swap file (size from RAM),
`vm.min_free_kbytes`, watermark and inotify sysctls, nofile limits. sshd, tailscaled and Docker are kept away
from both OOM killers.

All containers of system Docker share one group, `containers.slice`, with one memory limit (`DOCKER_MEMORY_MAX`, auto =
60 % of the RAM), and so do the containers of each account's own Docker (that account's limit minus 2 GB, if lower).
Reached, the kernel stops the biggest program in the containers, never an agent. Test and build containers stay in
`heavy.slice`. A container joins the group when it is started after Docker itself has restarted.

On a fresh installation, a newly joined machine or an upgrade, both the system job slice and each account's
job slice use disk weight 20. The memory module delegates the I/O controller within each account.
Both user settings accept local overrides. An existing user manager may need its next normal start
to pick up delegation. No running sessions need to be stopped for this change.
New `heavy` commands also request best-effort I/O priority 7 when available, including without a user manager.
These are relative priorities during contention. Devices and schedulers differ in which controls they honor.
Neither sets a bandwidth cap. Long-running services and work sent to a separate build daemon keep their own settings.

The check queue admits one job at a time when either the 10-second or 60-second average of full disk stalls
reaches 25 percent. Already admitted jobs keep running. The queue waits for 30 seconds clear before restoring
parallel starts. Memory and free-space checks still apply. The queue works even on devices that ignore weights.

### 3.6 Dev tools (`devbox`)

- **nix-ld** with a broad set of libraries: downloaded binaries run (node, the agents' native binaries, T3,
  uv's Pythons, rustup toolchains, bun, Playwright's Chromium, npm and pip packages with native parts).
- **envfs**: `#!/bin/bash`, `#!/usr/bin/python3` and a fixed `PATH=/usr/local/bin:/usr/bin:/bin` resolve, with a
  fixed fallback folder so updates never remount `/usr/bin`. treehouse's own scripts don't depend on it (their
  shebangs point at store paths).
- A toolchain in the system: Node, pnpm, bun, Python, uv, pipx, Go, rustup, a JDK, gcc/clang/make/cmake, git,
  gh, ripgrep, fd, jq, yq, sqlite, duckdb, tmux, ffmpeg, ImageMagick, Chromium, xvfb, biome, oxlint, ruff,
  ast-grep, actionlint, typos, restic. The whole list: [tools.md](tools.md).
- Docker (rootful, as treehouse uses it elsewhere; `docker` group for the owner). A switch never restarts it, nor an
  account's own Docker: that would stop every container. A new Docker counts as an update that needs a restart.
- Compiling C against system libraries needs `nix-shell -p <lib>`; prebuilt wheels and npm binaries don't.

### 3.7 The rest (`machine`)

sshd keys-only with treehouse's session limits, chrony, smartd, fwupd, a 2 GB journal, flakes on, CPU
side-channel protections on unless `machine.cpuMitigations = false`, data disks, and store cleanup that keeps the last N system versions by count
(never by age: an age rule deletes the only good fallback of a machine nobody changed for a while). Between those,
a build that finds less than 40 GB free first deletes unused store paths until 80 GB are (`nix.settings.min-free`, `max-free`).

The machine never sleeps: `sleep.target` and its kind are masked, and the lid and the sleep keys do nothing. NixOS's own
default is to suspend, and a machine that sleeps is gone for everyone who works on it. `machine.allowSleep = true;` gives that
back. The power button still turns it off cleanly (virtual machines are shut down with it).

**A full disk.** `DISK_RESERVE` (auto: 2% of the disk, 256 MB to 4 GB, none under 8 GB) is held back in a file and let go when less than
half of that is left (`lib/sbreserve.py`, checked every minute). What a full disk does, measured with T3 0.1.17 on a small ext4
image: a running T3 stays up but saves nothing, and saves again as soon as there is room; one that starts on a full disk exits,
so every restart and every wake-up fails. The reserve is time, not a limit.

**No disk quotas**, on purpose. ext4 can count each account's space, but switching that on for an existing system isn't safe
(tried in a VM, kernel 6.18, e2fsprogs 1.47):
- on a mounted system only the old way works (quota files, called deprecated by its own tools), and what programs write while it
  counts is missed: 48 MB of 145 MB in the test, for good;
- the ext4 feature needs the disk unmounted, so it would be switched on in the initrd. That works and counts right, but from
  then on an initrd without the `quota_v2` module can't mount the disk at all ("Failed to enable quota tracking"). The version
  before and the last good one don't have it, so the change takes away the very fallback a machine relies on (3.1);
- it wouldn't limit the biggest users either: what containers write belongs to root or to subordinate ids, not to the account.
  An account at its limit went on writing through those;
- an account at its limit is a full disk for that account: its T3 stops saving.

`/etc/treehouse/machine.json` holds what the hourly check needs to know about the configuration: the data disks, the drives, which
of them ask for a passphrase at start, the early-boot SSH port.

### 3.8 Nix builds on the other machines (`nixBuilders`)

`nix build`, `nix flake check` and NixOS VM tests run on whichever linked machine has room; the result ends
up in the store of the machine that asked, with the same output and exit code. Nobody types anything different.

- **Who decides.** Nix's daemon asks a *build hook* once per derivation. treehouse's
  (`lib/sharedbox-nix-hook`, logic in `lib/sbnixremote.py`) asks every machine for its load at that moment, picks with
  the same score as `box boxes` minus the builds it just handed out, and passes the build to Nix's own remote
  builder. Nothing runs in the background and there is no list of builders to keep.
- **What moves.** A build goes only where there is clearly more room (1.5 times this machine's and a core more), so the
  biggest idle machine keeps its own builds. A receiver needs 15% and at least 4 GiB of disk space free.
  A poor link at either end keeps the build here. Only small builds such as config files and wrappers can move over
  Wi-Fi, and only with less than one core free here. On cable those builds stay while this machine has 2 free cores.
  Builds with network access (fixed-output fetches) never move: they would have the other machine's network.
- **Trust.** Each machine has a root-only SSH key (`/etc/sharedbox/fed/nix_ed25519`); its public half travels in the
  signed roster, and `fed-sync` writes the others' into `/var/lib/treehouse/nix/authorized_keys`, each valid only from
  its machine's Tailscale address. It opens one account, `treehouse-nix`, whose only command is `nix-daemon --stdio`.
  No new port: this is the machine's sshd. Friends can't read the key, aren't trusted Nix users, and can't point the
  daemon at a builder; their sandboxed builds may run on another machine, they can't. Root on one machine can put
  paths into the others' stores (true of every Nix setup with remote builders): turn it off with
  `services.treehouse.nixBuilders.enable = false` where the machines have different administrators.
- **Failures.** A machine that doesn't answer in 1.5 s gets nothing. One that vanishes during a build is replaced by
  the next with room; when none is left the build stops and says so, and it isn't asked again for 10 minutes, so the
  same command builds here. Agents' `nix build` and `nix flake check` do that by themselves (`bin/sharedbox-route-shim`).
- `--builders ""` (or `--option builders ""`) builds here; builders you set yourself are used as they are.

## 4. treehouse itself on NixOS

**Files.** The package holds treehouse's code. `/usr/lib/sharedbox` and `/usr/share/sharedbox` are symlinks to
the current version's copy, swapped atomically at every activation (also when an older version boots or a
switch is rolled back), so every path treehouse's code, units and agents' habits use keeps working and always
matches the running system. `box` and the admin commands are in `/usr/local/bin` and `/usr/local/sbin` as before.

**Units are declared in Nix.** The unit files come from the package. Units that always run are started by the
module; units a runtime setting turns on or off (backups, the public site, the Telegram bot, net-guard, the
update timer) are switched by treehouse with a `Wants=` drop-in in `/etc/systemd/system.attached`, the one
systemd folder NixOS leaves alone (`lib/sbunits.py`). The timers whose schedule is a setting (scheduled
reboots, the weekly report) and per-account slice limits are written there too. Long-running services restart
when the package changes.

**`treehouse-setup.service`** runs at boot and after every switch that changes treehouse or its declared
settings: `install.sh --apply --state-only`, the part of the installer that isn't files or packages (config
file and its migrations, state folders, federation key, agent launchers, slice limits, which runtime units
are on, backups, `sharedbox-tune apply`, agent rules). The same code runs on every distro. On NixOS a plain
`install.sh` refuses and points here.

**`sharedbox-tune apply`** (every boot) does only what needs the running machine; what is a NixOS option (swap,
zswap, watchdog, earlyoom, SATA link power, sshd, journald, limits) is set in the module, and `box tune` checks both.

**Accounts made at runtime survive rebuilds.** Users stay mutable (`useradd` from invites and federation
works). Linger is left alone (`users.manageLingering = false`; a unit turns the owner account's on once, so their servers
run without a login), and the subordinate uid/gid ranges of runtime
accounts are saved and merged back after every switch. New accounts get the real bash path
(`/run/current-system/sw/bin/bash`; sshd refuses envfs's `/bin/bash`). The owner keeps their uid; treehouse's
service accounts and groups get free ids picked by NixOS (kept in `/var/lib/nixos/uid-map`), except on a
converted machine, which keeps the old system's numbers so files on disk keep their owners. Friends' uids are
the same on every machine (2000 up), as federation already does.

**PATH.** `/usr/local/bin` first, as elsewhere, for login shells, every system unit that doesn't set its own,
and every account's user manager (their T3 and what it starts).

**Agents and their toolchains** still come from `sharedbox-tools` into `/opt/sharedbox` with shims in
`/usr/local/bin`: they update nightly, much faster than any NixOS release.

**Package requests** (`box request install`): a friend's package goes into their own Nix profile
(`nix profile install nixpkgs#NAME`, as that account: no root, no system change, nothing for anyone else's PATH).
System-wide packages are managed by the owner: `/etc/nixos/treehouse-packages.json` + `treehouse-switch`.

## 5. Declared configuration and runtime state

| What | Where it lives | Who changes it |
|---|---|---|
| The OS, the machine layer, which treehouse units exist | `/etc/nixos/*.nix` + the module | `treehouse-switch` |
| This machine's facts (owner, keys, data disks, EFI size, wired) | `/etc/nixos/treehouse.nix` | setup writes it; later by hand or by an agent |
| treehouse settings fixed in Nix | `services.treehouse.settings` | Nix only (see below) |
| Every other treehouse setting | `/etc/sharedbox/sharedbox.conf` | the dashboard, `box`, as before |
| Friends' accounts, homes, linger, subuids | `/etc/passwd` etc. (mutable), `/home`, `/var/lib/systemd/linger` | treehouse (invites, federation) |
| treehouse state and secrets | `/var/lib/sharedbox`, `/etc/sharedbox`, `/srv` | treehouse |
| Agents and toolchains | `/opt/sharedbox`, `/usr/local/bin` | `sharedbox-tools` |
| Extra system packages | `/etc/nixos/treehouse-packages.json` | the owner or their agent |

**Settings fixed in Nix** are written to `/etc/treehouse/settings.conf` and copied by `install.sh --state-only`
into a marked block at the **end** of `sharedbox.conf`, so every reader (Python, the shell helpers, the
installer) sees them and they win (the last line of a key wins). `set_config` refuses to change them and says
where they come from. Removing a key from Nix removes it from the block, and the runtime value underneath
applies again. Secrets never go in `settings` (an assertion refuses keys that look like one): everything in a
NixOS configuration ends up in the world-readable store, and friends are local users.

**What reaches the owner, and when.** A NixOS machine is quiet by default (`services.treehouse.quiet`, which sets
`NOTIFY=quiet`): the owner hears right away only about an emergency (a failing disk or filesystem errors, the
disk filling up, a security hole being exploited right now, a machine that couldn't fix itself, anything that
could cost money) or a decision only a person can make. Everything routine, meaning what treehouse already
handled by itself (a restart it recovered from, an update it rolled back, a service it restarted, a package a
friend installed for themselves), goes into one daily digest at `DIGEST_TIME`, sent only when something
happened. The weekly report isn't mailed (the dashboard and `sudo sharedbox-health report` show it). Package
requests never wait for the owner: a friend's package goes into their own profile at once (section 4).
`quiet = false` (or `NOTIFY=all` elsewhere) gives every report and alert as it happens, as before.

**Problems for an agent.** `PROBLEM_AGENT=on` (off by default; `box problems on` sets it on all linked machines)
replaces the routine part of that: a problem goes to one agent thread that fixes it, and the owner gets only
emergencies and decisions: [messages.md](messages.md) lists every message there is. `box help problems` has the
behavior, `lib/sbproblems.py` the limits. To fix it in Nix,
set `services.treehouse.settings.PROBLEM_AGENT` on every machine.

**Rolling the OS back doesn't roll treehouse's state back** (config migrations, drop-ins, records). Migrations
must stay readable by the version before, as they already must for the update rollback on other distros.

## 6. Changes and updates

**One command for every change:** `treehouse-switch` (setup, updates, an agent's edit of `/etc/nixos`):
1. builds the new system; a build failure changes nothing;
2. takes a lock (one change at a time), remembers the running version, and runs the rest as its own systemd
   unit, so a switch that cuts the SSH session of whoever started it still finishes or rolls back;
3. switches, then checks for up to 5 minutes: sshd answering on port 22, the firewall still letting SSH in over
   Tailscale (3.3), Tailscale online or the gateway answering, the dashboard service running.
   When the installed version supports the local probe and answered before the switch, the new
   dashboard must return `ok` on `/healthz` three times in a row. The probe uses the machine’s
   configured port and address. A public proxy outage cannot force a rollback.
   With `--confirm` it also waits for `treehouse-switch confirm` from a **new** SSH connection (an agent on
   another machine reconnecting), the proof that the machine is reachable from outside. On that other machine run
   `treehouse-switch confirm --on MACHINE`, best before the switch starts and in the background: it opens a new
   connection for every try, waits for the new version, confirms it and says how it ended. (A connection shared with
   other commands can end while the switch runs; then nobody confirms, and a good version is undone.)
4. if the check fails, it sets the system profile back to the remembered version and switches to it, and
   records the failed one (automatic updates don't retry it);
5. boot counting covers what only breaks at the next boot.

**Automatic updates** (`sharedbox-autoupdate.timer`, nightly, `AUTO_UPDATE`): `sharedbox-update --auto` on NixOS
moves the `treehouse` input of `/etc/nixos/flake.lock` to the newest stable release of the NixOS line, tagged
`nixos-vX.Y.Z` (`UPDATE_FOLLOW=nightly`: the newest `nixos-…-nightly` pre-release) and runs `treehouse-switch`. Only forward. Linked machines take
it one at a time, in order of their names (`sharedbox-recovery update-gate`): each waits until every machine before it
runs the new version well. One that had to switch back, or couldn't start it, stops the rest. One that stops
answering is waited for up to 2 hours, then the rest don't update that night, nor on the next ones until it answers or a
newer release comes: the update may be why it is silent. Only a machine that was off since before that update is skipped, or one under planned maintenance (`box maintenance on`), which
doesn't update itself either. It never disturbs work (`lib/sbbusy.py`, the same for restarts): the new version is built first, then the machine waits up
to half an hour until no agent here works, no T3 here has a turn or subagent running (on any machine), and no linked
machine runs something here or moves data with it; otherwise it leaves it for another night and the machines after it go
on. Nobody watches this switch, so it also refuses a version that would stop running
containers (`treehouse-switch --automatic`), and a version that takes Tailscale down counts as unhealthy although the
local network works. nixpkgs follows the release's own lock (the
update refuses a lock whose nixpkgs isn't NixOS's own repository), so NixOS security updates arrive with
treehouse releases (below). A machine on a commit deployed by hand only moves to a release that contains it; until then
the audit says so. An update that needs a restart (a new kernel) gets it in a night in which nothing works
(`REBOOT_TIME`, waiting up to 2 hours); otherwise it tries again the next night, and the
nights are counted whichever version waits. The planned restarts (`SCHEDULED_REBOOT_DAYS`) skip such a night too. A version that didn't start is not restarted
into again: the machine runs the one before, and the other machines don't restart into it (they ask right before restarting).

Whatever keeps an update or a restart from happening is noted on the machine (`recovery/waiting.json`). After 3 nights the
main machine tells the owner, during the day: one message for all machines, with the reason (which account and program
kept a machine busy, which machine doesn't answer) and the one thing to do, again after a week at the earliest. The dashboard's "Update treehouse" button and `box friends update` run the same.

**What an update can't do.** `treehouse.nix` is written once, at setup; an update moves only the version. A release brings the
rare change that no program can make as a step (`share/update-steps/`, `lib/sbnews.py`; when one is right: CONTRIBUTING.md).
Every machine evaluates the steps at its hourly check, with checks that look at the machine itself:
`/etc/treehouse/options.json` says which `services.treehouse` options its configuration chose. An open step becomes a
problem for one agent (`box problems`); with that off, the owner dashboard and `box status` say it. The record is
`/var/lib/sharedbox/update-steps.json`. What each release changed ships with it (`share/whatsnew/`) and is on the dashboard's Update card
and in `box news`, with every version in between when a machine skipped some.

**Security fixes** reach machines without anyone making a release, once the repository variable `SECURITY_RELEASES` is
`on` (without it the workflow skips every job) and a first stable release exists. Every night `.github/workflows/security.yml` takes the
newest stable release, updates only its nixpkgs to the newest NixOS channel, and releases that as the next patch version
(`nixos-vX.Y.Z+1`) after every check of this flake (all VM tests: a bad version, a broken network, a crash, the rescue
system, ...) passed on that exact commit. The new nixpkgs has to be on NixOS's own channel branch. Unreleased work on main is never in it (only main's
workflow files are, because GitHub refuses the release otherwise; machines never run them). It does so when the packages are a
week old, or at once when the kernel, OpenSSH, OpenSSL, Docker or another package in `URGENT` (`.github/release.py`)
changed. A failed test means no release, and GitHub mails whoever set the schedule. The next release from main
must have at least as new packages: `release.py notes` refuses otherwise. The audit reports packages older than 3 weeks,
whatever the reason (no release, updates off, a held update).

**A withdrawn release.** A release tag can't be moved or deleted, so a bad release is taken back with a second tag on the same
commit: `nixos-vX.Y.Z-withdrawn` (`.github/release.py withdraw`), protected by the same rule. The updater reads both in one
`git ls-remote`:
- A machine that doesn't have the release skips it. One that runs it goes to the best other version, the same night and
  the same way as any update: one linked machine at a time, built first, only when nothing works there, checked, undone if
  unhealthy. Newer is better than older.
- Back only down to the floor: the highest `share/update-floor` of any release that ran on the machine (kept in `update.json`),
  and not to system packages more than 21 days older than the installed ones. If nothing fits, it stays and says so.
- The list is read again right before the switch, which can be hours after the first look. Without an answer from GitHub
  nothing is installed, and nothing goes back.
- Nothing is remembered as "available": a failure or a wait about a release that was withdrawn since is cleared.
- A withdrawal counts only on the commit of the release it names. So none can be made in advance or for a range of versions, and
  every newer release ends it. Whoever may make tags could withdraw each new one: when machines had nothing newer to install
  for 14 days because of withdrawals, they say so like any other wait (above), and the audit reports old packages after 21.
- Versions before 3.1.0 don't know withdrawals. A machine still on one installs a withdrawn release first, and leaves it the night after when
  there is a better one.

**Removing treehouse.** First, as each account: `python3 -I /usr/lib/sharedbox/sbhooks.py remove` (treehouse's hooks in
its Claude Code settings call programs that go away). Then take the module and `services.treehouse` out of the
configuration and switch with `nixos-rebuild` (`treehouse-switch` goes too). Accounts, homes, `/etc/sharedbox` and
`/var/lib/sharedbox` stay. Left over and safe to delete: `/etc/systemd/system.attached` (it
also holds the group servers' units), `/usr/lib/sharedbox`, `/usr/share/sharedbox` and the links to them in `/usr/local/bin` and `/usr/local/sbin`. The module also set up the
network, SSH, firewall and boot, so the configuration must cover those before treehouse goes.

## 7. Moving an existing treehouse machine onto NixOS

For a machine that runs treehouse on Debian/Ubuntu today, possibly far away. Nothing is wiped, nothing is
copied off and back, and until NixOS has proven itself on that hardware the old system stays the default and
every failure lands in it. `treehouse-convert` does each step; each step can be run again.

0. **Backup** to another machine, verified. **Secure Boot must be off** (the firmware would refuse NixOS's
   unsigned loader, and some firmware then waits for a key press): `prepare` refuses otherwise.
1. **`harden`: make the old system a safe fallback.** `panic=10` on its kernel command line (an early-boot panic
   reboots instead of waiting), GRUB never waits forever after a failed boot, the hardware watchdog armed by
   systemd. Then one restart of the old system, and `harden` again to check. It also adds
   `watchdog.stop_on_reboot=0`, so a measurement can show whether this machine's firmware keeps the watchdog
   counting across a restart (never relied on).
2. **`prepare`, while the old system runs:** writes the NixOS configuration (`/nixos/etc/nixos`), builds it (or
   takes one built on another machine), installs it into a folder of the existing root filesystem (`/nixos`),
   and copies the identity: SSH host keys, machine-id, the owner account's and friends' account lines with their uids,
   groups and the real bash path, linger, subuids, the `/usr/local` shims, a copy of Tailscale's state, and the
   service accounts' ids. It holds scheduled restarts (`REBOOT_HOLD_UNTIL`, 7 days). Then systemd-boot, the
   NixOS entries and the rescue entry go onto the existing EFI partition **without touching the firmware's boot
   order** (`--variables=no`; a firmware entry made with `--create-only`), the old system's copy on the EFI
   fallback path is put back, and every file the old system had on the EFI partition is checked byte for
   byte against before (a backup of the whole partition is kept too).
3. **One boot at a time, each returning to the old system by itself** (firmware `BootNext`, used up by that one
   boot):
   - `next-boot loader`: systemd-boot starts and chain-loads the old system: proves the firmware honours a
     one-time boot and runs systemd-boot;
   - `next-boot rescue`: the rescue system from RAM: proves the NixOS kernel, NIC, disk, watchdog and Tailscale
     on this hardware; back to the old system after 30 minutes unless claimed;
   - `next-boot nixos`: NixOS on trial. Its root is the `/nixos` folder of the same filesystem
     (`X-mount.subdir`); homes, `/srv`, treehouse's config and state, `/opt/sharedbox` (and `/var/lib/docker`
     where containers exist) are the old system's own folders, bind-mounted, so both systems see the same data.
     Same Tailscale identity, same SSH host keys, same T3 data and ports: links keep working with no
     re-pairing. Any failure, hang or reboot lands in the old system.
   One-time entries are named by their id, without the boot counter (`nixos-…+3.conf` is `nixos-….conf`).
   Whether this machine's firmware keeps the watchdog counting across a warm restart can be measured from
   the old system the same safe way: arm it for 2 minutes through a restart and hold systemd-boot's menu for
   6 minutes for one boot (`LoaderConfigTimeoutOneShot`); a reset during the menu means it does, the menu timing
   out into the old system means it doesn't. Either way the machine comes back by itself.
   Group servers (`box shared`) keep their registry and code in `/srv`; `shared-sync` writes a unit that the move
   left behind again and starts it.
4. **`promote`** (on NixOS) when every check passes: systemd-boot goes first in the firmware's boot order and
   `converted.promoted = true` (from then on NixOS manages its firmware entry, and systemd-boot replaces the old
   loader on the EFI removable path, so the drive boots NixOS in any PC: section 3.1; the old loader's copy stays
   in `\treehouse\fallback-before-nixos`). The old system stays in the boot menu ("previous system") and on disk
   under `/old-os` until `treehouse-remove-old` takes it off (7.2; its setuid programs, which get no more security fixes, don't work
   there). `undo` puts the old loader back on the removable path.

The converted layout (root in a folder, shared folders bind-mounted, old ids) is generated into
`treehouse.nix` (`services.treehouse.converted`); nothing is hand-written per machine.

### 7.1 Legacy-BIOS machines (`converted.boot = "bios"`)

A machine without UEFI keeps the old system's GRUB as its boot loader, and **nothing is ever written to an MBR or
a `bios_grub` partition** (only `treehouse-grub-disk` does that, by hand: 7.3). The /boot partition must be its own ext2/3/4 partition (GRUB writes its environment
block there); the root filesystem may be on LVM.

- **Files:** NixOS keeps its kernels, initrds (with their secrets appended), the rescue system and its own GRUB
  entries in `/boot/nixos/` (`treehouse-grub-entries`, run at every switch as `boot.loader.external`). The old
  system gets one script, `/etc/grub.d/43_treehouse-nixos`, whose block in grub.cfg `source`s
  `/boot/nixos/grub/entries.cfg`; `prepare` checks that update-grub changed nothing else of the old menu and that
  no file of the old system on /boot changed (a tar of /boot is kept in `/var/backups`). NixOS always leaves
  500 MB free on /boot for the old system's own kernel updates; versions that don't fit are left out, oldest
  first, never the current one, the last good one or the running one.
- **One-time boots** are GRUB's `next_entry` (what `grub-reboot` sets): `next-boot loader` boots NixOS's entry for
  the old system, `rescue` the rescue system, `nixos` the trial. `next-boot nixos` and `rescue` are refused until
  the loader boot has come back with `next_entry` used up (proof that GRUB clears it on this machine); NixOS also
  clears it at boot.
- **Trials:** until promoted, every NixOS boot is a trial: it reboots (into the old system) unless the health gate
  passes within `gateJobTimeout`, even for a version that passed on an earlier boot.
- **Promoted** (`promote` writes `/var/lib/treehouse/boot/promoted`; runtime state, so promoting makes no new
  version to prove), entries.cfg chooses by treehouse's GRUB boot counter `th_try` (the old system's
  `01_treehouse-fallback` counts; a boot that comes up clears it): 1 the current version (the last good one when
  the current one is recorded bad), 2 or not counted the last good one, 3 the old system, 4 the old system's rescue
  stage. Every `linux`/`initrd` line reboots when GRUB can't load it (GRUB's `fallback` takes entry numbers only,
  so it is never relied on). Every boot has a deadline: a trial must pass the health gate, any other boot must
  come up (multi-user) within `gateJobTimeout`, or it reboots and the counter moves on.
- **The old system as the fallback:** booted by the counter (stage 3) it holds its scheduled restarts for that
  boot (they would only go back into the failing NixOS) and tells the owner
  (`treehouse-nixos-fallback.service`, installed by `prepare`).
- **On NixOS** treehouse never rebuilds GRUB's menu, startup images or anything else on /boot; only
  `grub-editenv` and `grub-script-check` are on the PATH. After writing to /boot, the journal is flushed (`fsfreeze`), because GRUB
  reads ext4 without it.
- **Keep `UPDATE_BRANCH=release/2.4`** in `/etc/sharedbox/sharedbox.conf`: the file is shared with the old system,
  whose 2.4 updater would otherwise install main; NixOS's updater follows `nixos-v*` releases and ignores it.

### 7.2 Taking the old system off (`treehouse-remove-old`)

NixOS and the old system share one filesystem, mounted whole at `/old-os`: `/old-os/home` **is** `/home`, and
`/nix` lies in `/old-os/nixos`. Nobody deletes there by hand. `treehouse-remove-old` (as root) does it in steps that
can each be cut off and run again:

| Step | What it does |
|---|---|
| `plan` | Lists what goes, what is kept, what stays and why, with sizes. Changes nothing |
| `prepare`, then `treehouse-switch` | `converted.previousLoader` (`previousLinux`) leaves the configuration, so "previous system" leaves the boot menu. Legacy BIOS: also sets `converted.ownBootMenu`, so NixOS writes GRUB's whole menu |
| `hold` | Renames the old system into `/old-os/treehouse-held` (same filesystem: instant, nothing copied); moves its loader off the EFI partition into the same folder and removes its firmware entry (legacy BIOS: its kernels, startup images and saved menus off /boot) |
| restart, `check` | The version that booted passed its health gate, SSH and network are up, no new failed service, every shared folder is the same folder (inode) as before, two copies of the boot loader, two versions and the rescue system in the menu |
| `undo` | Until `delete`: every file, permission, loader file and firmware entry back where it was |
| `delete --yes` | Deletes the holding folder. Refused until `check` passes after a restart |

- **Removed:** only names on a list in the program: `/usr`, `/boot`, `/nix`, swap files, `/bin`-like links, caches,
  package databases. A name it doesn't know stays and is shown (`--keep NAME` moves it to the kept folder).
- **Kept** in `/old-os/kept-from-old-system` (root only, with a README): `/etc`, root's files, `/usr/local`, logs,
  mail, crontabs, `/var/backups`, databases, and everything in `/etc`, `/opt`, `/var` and `/var/lib` that isn't on the
  list. That includes `/var/lib/containerd`: `prepare` shares `/var/lib/docker` with NixOS, but a Docker that kept its
  images in containerd's store had them there, so containers made before the move have no image on NixOS.
- **Refused**, by path and by inode: a mount in any process's view (containers too), a folder named in fstab, a unit
  or `/etc/nixos`, a swap file in use, an open file, anything that contains or lies in one, another filesystem.
  Links are never followed.
- **What stays under `/old-os`** are the folders NixOS shares (homes, `/srv`, treehouse's, Docker's) and `nixos`.

**What catches a machine that won't start, before and after:**

| When | With the old system | Without it |
|---|---|---|
| A new version fails | 3 tries, then the last good version | The same |
| Every version fails | The rescue system, by itself | The same |
| The first loader file can't be read | The firmware's next entry: the old system | The firmware's next entry: systemd-boot's copy on the removable path (`treehouse-efi-fallback` keeps both the copy and the entry) |
| Somebody at the keyboard, or one boot chosen from NixOS or the rescue system | The old system in the menu | Older NixOS versions and the rescue system |

Lost: a second operating system whose kernel isn't on the EFI partition. It was never started by itself after a
failed NixOS boot, only by hand or when the firmware couldn't start systemd-boot. An EFI partition that can't be read
at all stopped both. The rescue system has no Wi-Fi (section 10): on a Wi-Fi-only machine it gives the versions
another try after 30 minutes, but nobody can sign in to it.

**On a legacy-BIOS machine** (`converted.ownBootMenu`), `/boot/grub/grub.cfg` is written by `treehouse-grub-entries`:

| Try (`th_try`) | With the old system | Without it |
|---|---|---|
| 1 | The current version | The same |
| 2, or not counted | The last good version | The same |
| 3 | The old system | The rescue system, by itself; it restarts after 30 minutes when nobody signs in |
| 4 | The old system's rescue stage | The last good version again |

Without `entries.cfg` the menu still starts the rescue system. The GRUB in the disk's first sectors and its modules in
`/boot/grub` stay the old system's: they don't change by themselves, need no updates to read this menu, and `hold`
and `delete` leave them alone. Turning `ownBootMenu` off puts the old menu back while its copy is there.

### 7.3 NixOS's own GRUB on the disk (`treehouse-grub-disk`, legacy BIOS, optional)

Not needed to take the old system off. It replaces the last piece of it, the GRUB in the disk's first sectors, and it is
the only treehouse program that writes there. Wrong bytes would need somebody at the machine, so each step is
proven before the next:

| Step | What it does | If it goes wrong |
|---|---|---|
| `build` | Makes the new GRUB as files in `/boot/nixos/loader` | Nothing on the disk's boot sectors changed |
| `test`, restart | The GRUB on the disk starts the new one, for one boot | It hangs: switch the power off and on, the normal start is back |
| `write DISK` | Only in a boot that came through exactly this new GRUB. Writes it into the free half of the BIOS boot partition, reads it back, then rewrites one sector, the disk's first | A power cut leaves the old GRUB or the new one, both whole |
| restart, `status` | Shows which GRUB each disk starts and which disk the BIOS started | A disk that doesn't start needs somebody at the machine: another disk with GRUB, or a USB stick and `undo` |
| `undo DISK` | Writes the old first sector back; the old GRUB is still in its half | |

One disk at a time, with a restart in between, and with somebody able to reach the machine that day.

## 8. What the Debian/Ubuntu install did that NixOS does not

From 3.0 treehouse is NixOS only; section 7 moves an older machine over. Until then nothing fails there at night: its
updater only looks at plain `vX.Y.Z` tags, never at `nixos-vX.Y.Z`, and `install.sh` run by hand stops with one line
before changing anything.

| On Debian/Ubuntu | On NixOS |
|---|---|
| `install.sh` copies files and writes units | The package and the module; `install.sh --state-only` for state |
| Self-update: `git archive` of a checkout + `install.sh` | Flake input bump + `treehouse-switch` with automatic rollback |
| apt installs (`sharedbox-tools`' apt lists, package requests, smartmontools, restic, oomd) | The devbox part; requests into the friend's own Nix profile; `treehouse-packages.json` for the owner |
| unattended-upgrades, apt timers moved to the night | NixOS updates arrive with treehouse releases |
| netplan (wired any-port file), ufw | networkd and nftables in the module |
| Wi-Fi moved to treehouse's any-dongle config (`wifi-setup`) | Left to the person's NetworkManager; net-guard's Wi-Fi standby is idle |
| sysctl.d, modules-load.d, udev rules, wired port settings, limits.d, sshd drop-ins, /etc/gitconfig written at install or by tune | NixOS options in the module, from the same values (`etc/sysctl-*.conf` is read by the module) |
| GRUB recovery entries, initramfs checks | systemd-boot counting, per-version initrds, the rescue entry |
| `/etc/cron.allow` limits | No cron on a treehouse NixOS machine |

## 9. Tests

`nix build -L --no-link .#checks.x86_64-linux.NAME` runs one (QEMU q35 has the same Intel TCO watchdog as real machines);
`nix flake check` runs them all; which ones GitHub runs, and when, is in `.github/workflows/checks.yml` and `.github/vm_tests.py`. The code is in `nix/tests/`:

| Test | Proves |
|---|---|
| `eval-sample`, `eval-converted-bios`, `eval-converted-uefi` | A typical configuration, and those of machines moved in place, evaluate and build |
| `vm-basics` | Boot blessed and recorded as last good, watchdog armed, firewall (private network SSH yes, other ports no, passwords no); the dashboard answers and a friend's account made at runtime survives a switch, a crash and a restart; kernel panic reboots, frozen PID 1 -> watchdog reset; the wired port has the `fq` queue and GRO forwarding; SSH to a machine in `BOXES` reuses one connection |
| `vm-unreachable` | A version that can't reach its gateway reboots itself 3 times, then the last good one boots and is blessed |
| `vm-never-started` | Four versions installed without a restart, the newest one bad, "last good" set wrong by hand, more versions than the menu keeps: 3 tries, then straight back to the version that had started |
| `vm-missing-disk` | A version whose initrd waits for a missing disk reboots and falls back, and gets no nightly restart again |
| `vm-hang` | A unit that hangs before the system is up: the deadline reboots, the last good version boots |
| `vm-all-bad` | Every version bad -> the rescue entry boots by itself -> unclaimed, it gives the versions another try |
| `vm-initrd-ssh` | SSH into the initrd during a held boot |
| `vm-switch` | `treehouse-switch` to a version that cuts SSH: switched back by itself |
| `vm-firewall` | `treehouse-firewall-check`: a good firewall passes; one that drops SSH from Tailscale is switched back, and at boot falls back, although Tailscale's own table names `tailscale0`; turned off in the configuration it passes |
| `vm-moved-drive` | A promoted machine whose removable path holds a shim + fbx64 stand-in for the old system: with empty NVRAM it lands on the old system (the bug); after a switch, empty NVRAM boots NixOS and the firmware entry is re-created; fbx64's entry ahead of it is moved back; the old system boots from the menu; a full EFI partition leaves the old loader intact |
| `vm-remove-old` | A machine moved in place loses its old system: what is in use is refused; power cuts in `hold`, `undo` and `delete`; `undo` gives back every file, inode, loader file and firmware entry; a bad version still falls back; the first loader file gone: the firmware starts the copy; homes, `/data`, Docker's volumes and the Nix store byte for byte |
| `vm-remove-old-bios` | The same on legacy BIOS with the root on LVM and the old GRUB on two disks: NixOS's own menu; a version that never gets reachable and a kernel GRUB can't load; the rescue system as the third try; a broken new GRUB costs a power cut; the new one tried, written, undone and written again with power cuts around the switching sector; the BIOS starting the other disk |
| `vm-unit-suite` | The unit suite and the gate test pass when the owner runs them on a treehouse machine, and change none of its units |
| `vm-builders` | Two machines, real `fed-sync`: an ordinary account's build runs on the bigger one and its result comes back, a failing build fails once, fetches stay, that account can't use the key or name a builder, a machine that dies during a build |
| `vm-browsers` | Two machines, two accounts, a real Playwright and Chromium: the first run stays and prepares the other machine, the next one's browser runs there by treehouse's own choice and sees an app that is only here; one group with a limit, below other work; another account there can read nothing of it and nothing listens; a stopped run leaves nothing; six runs at once keep to the limit; a test runner blocked for 20 s; a page that needs too much memory; a machine that dies during a test |
| `vm-browser-features` | 100 things a page can do or see (addresses, public to local requests, WebRTC, uploads, time zone, fonts, errors), with the browser here and there: every value the same but the listed ones |
| `vm-backup` | Two linked machines, a second drive in one: a configuration from before BACKUP_AUTO stays as it was; a drive without room is refused; `box backup auto on --all` sets both ends up; snapshots, passing test restores with a database in use, the drive's password on the other machine; a drive that fills up stops the backups, a damaged repository fails the test restore |
| `vm-emergency` | Three machines and a stand-in for Telegram: only the standby gets a copy of the bot's sign-in and it shows up nowhere else, the main machine dies and exactly one message goes out, from the standby; an emergency elsewhere and "back" are written into that message; off deletes the copy, also one on a machine that was off at the time |
| `vm-full-disk` | One account fills the disk: another one's T3 can't save, and can't start; the minute timer lets the reserve go, that T3 is back by itself, the problem list names the folder that grew, nobody's files are deleted, and the reserve comes back with the room. A data drive that isn't mounted, a program stuck on a suspended drive next to a busy one; no sleep, and the power button shuts down cleanly |
| `vm-drives` | A second drive: idle folders of two accounts move there from `/tmp` once the system's disk has little room, their paths go on working, nobody reads another account's; two weeks later they go, and a link moved into a home gets its files first; a drive that stops answering holds up neither the cleanups nor sign-ins, and is on the problem list |
| `vm-workspaces` | Two machines, one agent at work on the other with its own service: a power cut there (also half way through a second start and a save) and one at home. Saved work is home before it, saving goes on after it, services come back when asked for, nothing is saved twice |
| `vm-screen` | Two accounts, each with a private screen, on a machine without Tailscale: the other account can't open the screen, its sockets or its pictures; nothing listens on the network, the viewer page only on the machine itself and its link once; the screen is in its agent's control group and gone with it; `box check` after an update tries tools, a browser click and a screen as each account, and a browser that doesn't start gets on the list of problems and off it again |
| `vm-accounts` | The owner account's servers run without a login; a friend sets up their own Docker, runs a container and reaches its published port, and all of it is back after a restart; containers are in the limited group, and a switch to a changed Docker unit stops none |
| `vm-container-ports` | A container that publishes on every address, IPv4 and IPv6: a switch closes it to the home network without restarting Docker or cutting an open connection; this machine, Tailscale, other containers, an account's own Docker and outgoing traffic work as before; a port opened on purpose is reachable |
| `vm-first-start` | The login screen without internet, with a sign-in waiting, with the coding agents missing (never "ready"), ready; a planned restart shows up and goes away again; signed out later it offers no sign-in |
| `vm-crash-log` | A machine without UEFI keeps a kernel crash's last lines over the restart |
| `vm-rescue-image` | The rescue system boots from RAM: SSH with the key from the EFI partition, Tailscale's state copied, watchdog on; unclaimed, it gives the newest versions another try and reboots |

The USB installer (2.1) needs the internet, so its test isn't a Nix check: `nix/tests/install-vm.py` makes a stick
from an image with `treehouse-stick`, starts a UEFI computer from it as a USB drive its firmware prefers, and looks at
the result (what it proves is at its top). `.github/workflows/image.yml` runs it on the exact file before a release
publishes it, with the right clock and with one that is years behind, and `install-check.yml` every night on the
published release; `tests/test_nixos_installer.py` covers the decisions, `stick.yml` writes to virtual drives on
macOS, Windows and Linux. Two more things need the internet or another system's disk image, so they are rehearsed in a
VM that `nix/tests/uefi-vm.sh` starts: `treehouse-setup` on a fresh NixOS (`nix build .#test-fresh-image`), and
`treehouse-convert` on an Ubuntu image (harden, prepare, one-time boots back to the old system, promote).

### Keeping a second backup on another drive

On a machine that already keeps backups, add `backupMirror = "/data2";` under `services.treehouse`.
The folder must be the mount point of a different physical drive declared in `dataDisks`. Leave it unset
on machines without a spare drive. Nothing is formatted. The timer checks hourly for completed snapshots,
including this machine's own local or remote treehouse backup and each machine it accepts backups from.
It copies the newest hourly snapshot with `restic copy`, so a broken source or a deleted snapshot does not
erase the second copy. A remote source uses the network. The first copy can take hours.

`journalctl -u sharedbox-backup-mirror` shows which machines have copies. A listing check is not a test
restore. For a restore use the same recovery password as the original with the independent repository at
`/data2/treehouse-mirror/NAME`. Keep recovery credentials on a separate machine. **Old copies** stay
until less than a fifth of the drive is free. Then the ones go that are older than the days backups are kept in full
(`BACKUP_SERVE_KEEP_DAYS`), aren't among 7 daily, 4 weekly and 3 monthly ones, and were thinned out of the original too. An original
that was emptied, lost or replaced takes nothing with it here. A copy won't start below 10% free. The two drives on the same machine do not protect
against losing that machine. Keep another copy elsewhere.

## 10. Known limits

- A kernel that hangs silently in its first seconds, before the initrd arms the watchdog, and isn't caught by
  the lockup detectors, can't be reset by software. That window exists on every boot of every distro.
  Firmware that keeps the watchdog counting across a restart would close it. Measured with the method in
  section 7: QEMU's ICH9 keeps it running; the one office desktop measured (Intel 8-series chipset) stops it during POST.
- The rescue system and early-boot SSH have no Wi-Fi (the firmware for Wi-Fi chips is too big for the EFI
  partition): on a Wi-Fi-only machine they can't be reached, and the rescue system's 30-minute timer is what
  brings it back. Boot counting, the health gate, the watchdog and every deadline work the same.
- A machine frozen so hard that the watchdog chip also fails, a dead disk or power supply, and a power cut on
  firmware not set to power on again need hardware (a smart plug) or a person.
- Boot counting and the rescue entry need UEFI with systemd-boot, or (a machine moved in place) the old system's
  GRUB with treehouse's counter (7.1). Early-boot SSH and the initrd have no Wi-Fi.
- A drive moved to another PC boots the version that was current; the first boot on the new hardware is not a
  trial (a version that can't drive the new PC's disk or network ends in the deadlines, the watchdog and boot
  counting of a new version only). Legacy BIOS: the drive boots in a PC that can boot it the legacy way (CSM);
  GRUB's MBR code and every path it reads are on the drive, nothing is in NVRAM.
- Legacy BIOS, moved in place: a kernel file that is complete but corrupt on disk loads in GRUB and stops in its
  decompressor before the watchdog is armed (copies are read back from the disk after writing, which makes this
  unlikely); GRUB's own environment writes (`save_env`) on the machine's BIOS can't be tested in a VM, so the first
  boot after `harden` records `th_try` as GRUB left it.
- Updates trust the GitHub repository's release tags, as on other distros (no signed tags yet).
- Compiling against system C libraries needs `nix-shell -p`.
