# vmlab: boot-safety and remote-recovery tests in QEMU/KVM

A reproducible lab of Ubuntu 26.04 VMs that boot the way the real machines do (dracut initramfs, GRUB, UEFI or
legacy BIOS, systemd hardware watchdog, ufw that only lets Tailscale in), plus injectors for the faults that
leave a machine unreachable, and a runner that records what happens with and without recovery software.

Nothing here runs in the unit test suite (`python3 -m unittest discover -s tests` does not descend into this
directory): it needs KVM, ~10 GB of disk and minutes per scenario.

## Requirements

- Linux host with KVM (`/dev/kvm` writable by you), `qemu-system-x86_64` (tested with 10.2), OVMF
  (`/usr/share/OVMF/OVMF_CODE_4M.fd`, `OVMF_VARS_4M.fd`; override with `VMLAB_OVMF_CODE`/`VMLAB_OVMF_VARS`),
  `qemu-img`, `ssh`/`scp`/`ssh-keygen`, Python 3.10+ (stdlib only). ImageMagick `convert` is optional (turns the
  final screen dump into a PNG).
- No root, no bridges, no taps: host access is QEMU user-mode networking, the private LAN is a small userspace hub.
- Disk: ~0.8 GB cloud image + ~2 GB per base image + ~1-2 GB per VM overlay and per snapshot.
  RAM: 2 GiB per VM (a scenario runs two: the target and the peer). The builder uses 4 GiB once.
- Everything big lives in `$VMLAB_HOME` (default `~/vmlab-recovery`), never in the repo.

## Quick start

    cd tests/vm
    ./vmlab.py build                      # ~10 min: download + verify image, build uefi and bios base images
                                          # (a rebuild refuses while VMs made from the old bases exist: their
                                          # disks are overlays on them; destroy them or pass --force)
    ./vmlab.py up oakbox                  # first start: personalize, snapshot 'clean' (~1.5 min)
    ./vmlab.py up birchbox --variant uefi
    ./vmlab.py up aspenbox --variant bios
    ./vmlab.py ssh oakbox ping -c1 birchbox          # private LAN (192.168.77.0/24)
    ./vmlab.py lan-ssh birchbox on                   # lab-only ufw rule, then:
    ./vmlab.py ssh oakbox ssh -o StrictHostKeyChecking=no lab@birchbox hostname
    ./run_recovery_tests.py --mode baseline          # all scenarios, uefi; or --only a,b --variants uefi,bios
    ./vmlab.py down oakbox birchbox aspenbox

Run long things in the background (`./run_recovery_tests.py ... > run.log 2>&1`); the runner needs no terminal.

## What `build` makes

1. Downloads `ubuntu-26.04-server-cloudimg-amd64.img` and `SHA256SUMS` from cloud-images.ubuntu.com and checks
   the hash (re-downloads on mismatch).
2. Boots the stock image as a *builder* (UEFI) with a NoCloud seed served over HTTP to QEMU's user-mode network
   (`-smbios type=1,serial=ds=nocloud;s=http://10.0.2.2:PORT/`, no ISO tools needed). cloud-init creates user
   `lab` with the harness key (`$VMLAB_HOME/keys/harness_ed25519`) and passwordless sudo. This is the only
   cloud-init run: the targets are copies of the builder with `/etc/cloud/cloud-init.disabled`.
3. `guest/build-target.sh` (in the builder) installs `linux-generic`, `ufw`, `efibootmgr`, `ethtool`,
   `wakeonlan`, then lays out a blank disk per variant and rsyncs the running system onto it:
   - **uefi**: GPT, ESP 512 MiB vfat on `/boot/efi`, ext4 root by UUID with `/boot` inside it,
     `grub-efi-amd64` + `grub-efi-amd64-signed` + `shim-signed` (grub-pc removed).
   - **bios**: GPT, 1 MiB `bios_grub`, 1 GiB ext4 `/boot` by UUID, LVM PV with `ubuntu-vg/ubuntu-lv` ext4
     root (fstab by `dm-uuid-LVM-...` like the server installer), `grub-pc` (EFI packages removed).
   The chroot builds a generic (`--no-hostonly`) initramfs, because dracut in a chroot would record the builder's
   disks.
4. Boots each target on its own firmware (OVMF or SeaBIOS) and runs `guest/finalize.sh`: `/swap.img`,
   keys-only sshd, `RuntimeWatchdogSec=60s`, ufw, GRUB registered with the firmware (NVRAM entry on UEFI,
   MBR/bios_grub on BIOS), then `dracut --force --regenerate-all` **with Ubuntu's defaults**, which on an
   installed system means hostonly (see below). It reboots once to prove the result boots, then the disk is
   compressed into `$VMLAB_HOME/base/{uefi,bios}.qcow2` (+ `uefi-vars.fd`).

Facts files: `base/stock-image-facts.txt` (the cloud image as shipped), `base/{uefi,bios}-facts.txt` (the
finished bases: partitions, fstab, initramfs waits, GRUB menu, watchdog, ufw, sshd).

### Image facts worth knowing

- The 26.04 cloud image **already uses dracut** (`dracut 110-11ubuntu0.1`; `initramfs-tools` is not installed,
  only `initramfs-tools-core`). Kernel `7.0.0-48-generic` via `linux-virtual`; the build adds `linux-generic`.
- Ubuntu's dracut config has no `hostonly=` line, so dracut's own default applies: **hostonly**. The initramfs
  shipped in the cloud image is generic (made in the image build), but the first `dracut -f` on a running system
  writes `devexists` waits for `/boot`, `/boot/efi` (and root) by UUID into
  `var/lib/dracut/hooks/initqueue/finished/`. That is the mechanism behind `stale_initramfs_device_wait`.
- Stock cloud image layout: GPT, root ext4 (`vda1`), separate `/boot` ext4 (`vda13`), BIOS boot (`vda14`), ESP
  (`vda15`, `EFI/ubuntu/{shimx64,grubx64,mmx64}.efi`, `EFI/ubuntu/grub.cfg` = `search.fs_uuid <boot fs> root;
  configfile`), fstab by LABEL. It ships both `grub-pc` and `grub-efi-amd64-signed`. The lab bases do not keep
  this layout; they match the server-installer layouts above.
- `kernel.panic = 0` (a panic never reboots by itself), `RuntimeWatchdogSec` is 0 by default (the lab sets 60 s
  like the fleet), `GRUB_TIMEOUT_STYLE=hidden`, `GRUB_TIMEOUT=0` (kept), recordfail as shipped.

### Lab-only differences from a real machine (all marked "vmlab harness-only" in the guest)

| What | Why |
|---|---|
| NIC `mgmt0` (QEMU user-mode, `hostfwd 127.0.0.1:PORT->22`), `/etc/netplan/01-vmlab-mgmt.yaml` | The host's SSH path into the VM. Real machines have Tailscale here. |
| ufw rule `allow in on mgmt0 to any port 22` (comment `vmlab harness-only`) | Lets the harness in. Everything else is the fleet's: default deny incoming, `allow in on tailscale0`. LAN SSH is **blocked** by default, like the fleet; `vmlab.py lan-ssh NAME on` adds a lab-only LAN rule. |
| `console=ttyS0,115200n8` + `GRUB_TERMINAL="serial console"` | GRUB, kernel and systemd output is captured per boot. |
| Root autologin getty on ttyS1 (`console.sock`) | Inspect a VM whose network is broken. Not used by any probe. |
| `force_drivers+=" i6300esb "` in `/etc/dracut.conf.d/90-vmlab-watchdog.conf` | i6300esb's udev autoload hits Ubuntu's watchdog blacklist (`deny-listed (by kmod)`) even with the fleet's `install` override, so systemd never armed it; loading it from the initramfs gives the early watchdog a board's iTCO_wdt has. |
| `pvpanic` device, `-action panic=none` | QEMU reports `GUEST_PANICKED`; the guest still sits at the panic like real hardware. |
| LAN NIC is an emulated Intel `e1000e` | Real machines have Intel NICs. QEMU's e1000e (and igb) report `Supports Wake-on: d`, so `ethtool -s lan0 wol g` fails in the lab (e1000 claims `umbg` but refuses too). Wake-on-LAN itself is emulated by the hub (below). |

## VMs, networks, logs

`vmlab.py up NAME [--variant uefi|bios]` creates a qcow2 overlay on the base image (plus a private copy of the
OVMF vars), starts QEMU (KVM, q35, `-cpu host`, 2 vCPU, 2 GiB, virtio disk with serial `vmlab-root`,
`i6300esb` watchdog with `-action watchdog=reset`, QMP sockets, `-no-shutdown`) under a detached *supervisor*
process, and on the first start personalizes it (`guest/personalize.sh`: hostname, machine-id, SSH host keys,
static LAN address, peer key, `/etc/hosts` for all lab VMs), reboots it and saves snapshot `clean`.

- **LAN**: every VM's second NIC (`lan0`, MAC `52:54:00:77:00:NN`, `192.168.77.(10+N)/24`) connects with
  `-netdev stream` to `$VMLAB_HOME/lan/hub.sock`, a userspace Ethernet hub (`vmlab.py _hub`, started on demand,
  exits after 10 idle minutes). It forwards every frame to every other VM, so ARP, broadcast and WoL work.
  It also plays the NIC's Wake-on-LAN logic: a magic packet for the LAN MAC of a VM that is powered off
  (`poweroff --hard`, or a guest `poweroff`, which leaves QEMU in `shutdown` state) powers it on
  (`system_reset` + `cont`). Log: `lan/hub.log`.
- **Host -> VM**: `vmlab.py ssh NAME CMD` (user `lab`, harness key, `127.0.0.1:<ssh_port>` from `state.json`).
  VM -> VM: `ssh lab@<peer name or 192.168.77.x>` with the peer key in `~lab/.ssh/id_ed25519` (if ufw allows).
- **Serial**: the supervisor splits ttyS0 into `vms/NAME/serial/boot-NNN.log`, a new file on every QMP `RESET`
  event (guest reboot, watchdog, `reset`, WoL); `serial.log` has all boots with `===== vmlab boot N =====`
  markers; `current-boot.json` says which is live. `restore` starts the numbering again at boot 1 (the previous
  logs move to `serial-before-restore/`), so a log from the disk's earlier life is never read as a new boot. `vmlab.py classify NAME` turns a boot log into a stage
  (`grub_error`, `kernel_panic`, `initrd_device_wait`, `dracut_emergency`, `emergency_mode`, `multi_user`, ...).
- **Events**: `vms/NAME/events.jsonl`: QMP events (`RESET`, `WATCHDOG`, `GUEST_PANICKED`, `SHUTDOWN`, ...) and
  vmlab's own (`VMLAB_BOOT`, `VMLAB_POWER_ON`, `VMLAB_LINK`), with timestamps.

Other commands: `down NAME... [--hard]`, `reset NAME` (hard reset button), `poweroff NAME [--hard]` (ACPI power
button, or a power cut that WoL/`poweron` undoes), `poweron NAME`, `link NAME mgmt|lan up|down` (pull a cable;
`link NAME mgmt down` is the closest thing to "Tailscale is down"), `wait-boot NAME [--timeout S] [--until
ssh|multi-user|REGEX]`, `console-tail NAME [-n N] [--all-boots] [-f]`, `scp NAME SRC... DST` (guest paths start
with `:`), `push NAME LOCALDIR GUESTDIR` (tar a directory in as root), `inject NAME FAULT [k=v...]`, `faults`,
`snapshot/restore NAME TAG`, `snapshots NAME`, `status`, `destroy NAME...`.

## Faults (`faults.py`)

Each injector is a root shell script run over the harness SSH path. It is idempotent (marker in
`/var/lib/vmlab/faults/`), prints what it changed, and schedules a normal `systemctl reboot` 3 s later from inside
the guest when the fault needs a boot to bite (so it works even when the fault cuts off new SSH connections).

| Fault | What it does | Baseline (nothing installed) |
|---|---|---|
| `stale_initramfs_device_wait` | `dracut -f` while the ESP (uefi) or `/boot` (bios) exists, then reformat it with a new volume id / `tune2fs -U random`, restore its files, fix fstab, do **not** rebuild the initramfs (bios also re-runs `grub-install`/`update-grub`, which GRUB needs to find the new `/boot` and which does not touch the initramfs) | initrd waits, then dracut emergency shell, forever |
| `broken_fstab` | non-`nofail` fstab line for a UUID that does not exist | emergency mode, forever (LAN ping only) |
| `broken_netplan` | `mode=yaml`: an invalid netplan file (generator writes nothing); `mode=iface`: every `macaddress:` match points at a MAC no NIC has | not recorded |
| `sshd_down` | `mode=config`: sshd config syntax error; `mode=disabled`: ssh.socket/ssh.service disabled and masked | boots, no SSH (config mode) |
| `firewall_lockout` | `ufw reset`, default deny incoming, no allow rules at all (acts immediately) | not recorded |
| `kernel_panic_at_boot` | new first GRUB entry (the default) boots the kernel with no initramfs and `root=/dev/vmlab-nonexistent` | panic, forever |
| `kernel_panic_runtime` | `echo c > /proc/sysrq-trigger` | not recorded |
| `hang` | SCHED_FIFO 99 busy loop on every CPU, RT throttling off, fair deadline server runtime 0: PID 1 never runs again and stops pinging the watchdog | watchdog reset after ~60 s (manual run); without the watchdog: hung, rcu stall messages only |
| `disk_full` | root filesystem filled to 100 % including reserved blocks | not recorded |
| `bad_kernel` | version `<cur>-999` becomes the newest (top) GRUB entry; `mode=initrd`: working vmlinuz + initramfs cut to 1/3; `mode=vmlinuz`: vmlinuz cut to 1/3 | initrd mode: panic, forever |
| `full_hang_initrd` | dracut module whose pre-mount hook sleeps forever, built into the current kernel's initramfs only | not recorded |

"not recorded" = no baseline run yet. Every fault also takes `reboot=hard` (`vmlab.py inject NAME FAULT reboot=hard`,
or `"reboot": "hard"` in a scenario): `sync`, then sysrq `b` 3 s later, so nothing that runs at a clean
shutdown gets a chance. `stale_initramfs_device_wait_hard` and `broken_fstab_hard` in scenarios.json use it.

## Scenarios and the runner

`scenarios.json` lists scenarios: a fault + params, how long to watch, the watchdog action, and two expectation
lists: `baseline_expect` (what happens with nothing installed; the baseline run checks the lab still reproduces
the failure) and `expect` (what the recovery software must achieve). Predicates are documented at the top of the
file: `probe` (host_ssh, peer_lan_ping, peer_lan_ssh: became true at least once / never), `stage` (how the last
boot ended), `serial` (regex over every boot after the injection), `event` (QMP event count), `kernel`,
`cmdline`, `guest` (shell over SSH at the end), `any`.

Per scenario and variant the runner: restores the target's `clean` snapshot (birchbox = uefi, aspenbox = bios;
oakbox is the peer on the LAN and stays up for the whole run), boots it, runs the **setup hook** if given,
injects the fault, then probes every ~8 s until `timeout` (or earlier once a purely positive expectation holds),
and writes `$VMLAB_HOME/results/<mode>-<date>-<time>/<scenario>-<variant>/` (a new folder per run; `--out DIR`
to choose): `result.json` (timeline of probes, boots with
stages and markers, events relative to the injection, verdicts, timings), `serial-boot-NNN.log` (raw),
`serial-clean.txt` (ANSI stripped), `events.jsonl`, `inject.txt`, `screen.png` (VGA at the end), and
`summary.{json,txt}` for the run.

Only boots after the injection count: when the fault reboots the VM (and always in recovery mode), probe answers
from the boot that was running when the fault went in are ignored, a VM that does not start rebooting within 180 s
is an error, and a recovery run with no boot after the injection fails. The LAN probes go through the peer, which
is checked before the fault and in every probe round; if it stops answering, the scenario is an error (an
unreachable peer would otherwise look like an unreachable target).

Wiring in the recovery component (the hook runs on the host, with a shell):

    ./run_recovery_tests.py --mode recovery --variants uefi,bios \
      --setup-cmd '{vmlab} push {vm} {repo} /opt/sharedbox && {vmlab} ssh {vm} sudo /opt/sharedbox/lib/sharedbox-recovery setup'

Placeholders `{vm} {peer} {variant} {repo} {vmlab} {result_dir}` (also exported as `VMLAB_*` env vars). If the hook
reboots the VM, the runner waits for SSH again before injecting.

## Baseline results (nothing installed)

Recorded with `run_recovery_tests.py --mode baseline --variants uefi,bios --only control_reboot,stale_initramfs_device_wait,broken_fstab,sshd_down,kernel_panic_at_boot,bad_kernel`:
12 of 12 reproduced their expected baseline. Evidence per case in `$VMLAB_HOME/results/baseline/<scenario>-<variant>/`.

| Scenario | uefi | bios | What the serial console shows |
|---|---|---|---|
| `control_reboot` | back, SSH at +21 s | back, SSH at +22 s | normal boot to `login:` |
| `stale_initramfs_device_wait` | hung forever | hung forever | initrd: `dracut-initqueue: Warning: .../devexists-...<old UUID>.sh` every 0.75 s for ~3 min, `Warning: Could not boot.`, `Warning: /dev/disk/by-uuid/<old UUID> does not exist`, then the dracut emergency shell waiting for Enter. No network at all (not even ping). Same mechanism on uefi (old ESP id) and bios (old /boot UUID). |
| `broken_fstab` | emergency mode | emergency mode | `Timed out waiting for device` (90 s), `Dependency failed for local-fs.target`, `You are in emergency mode ... Press Enter`. The LAN answers ping from +112 s (networkd is up) but no SSH. |
| `sshd_down` | up, no SSH | up, no SSH | reaches `login:`; LAN ping works, SSH refused on every path |
| `kernel_panic_at_boot` | panic, forever | panic, forever | `Kernel panic - not syncing: VFS: Unable to mount root fs on unknown-block(0,0)` (kernel.panic=0: no reboot; the watchdog is never armed this early) |
| `bad_kernel` (initrd) | panic, forever | panic, forever | `BOOT_IMAGE=.../vmlinuz-7.0.0-999-generic`, `Initramfs unpacking failed`, `VFS: Unable to mount root fs` panic; GRUB never falls back to the working kernel |

Not yet recorded: `broken_netplan(_iface)`, `firewall_lockout`, `kernel_panic_runtime(_no_watchdog)`,
`hang(_no_watchdog)`, `disk_full`, `bad_kernel_vmlinuz`, `full_hang_initrd`, and the `*_hard` variants. A manual
`hang` run with the watchdog armed: QEMU `WATCHDOG` (action reset) 56 s after the hang started, SSH back 12 s later.

Caveat: these baselines were recorded on base images whose i6300esb driver did not load (Ubuntu's blacklist, see
`guest/finalize.sh`), so systemd had no hardware watchdog in that run. None of the six cases depends on it (both
panics happen before userspace; in the initrd and emergency-mode hangs PID 1 is alive and would keep pinging), but
re-run them once on the current bases to confirm.

## Timing (8-CPU host, KVM)

| Step | Time |
|---|---|
| `build` (both variants, image cached) | ~8 min (first download of the 0.8 GB image extra) |
| `up NAME` first time (boot + personalize + reboot + snapshot) | ~45 s |
| `up NAME` from a snapshot / clean boot to SSH | ~12 s |
| Scenario overhead (restore snapshot, boot, inject, reboot starts) | ~20 s |
| `control_reboot` (stage check needs the window) | ~3 min |
| `sshd_down` | ~3.7 min |
| `kernel_panic_at_boot`, `bad_kernel` | ~4.4 min |
| `broken_fstab` | ~5.4 min |
| `stale_initramfs_device_wait` | ~6.3 min (the injector rebuilds the initramfs: ~30 s) |
| The 6 scenarios x 2 variants above | 54 min |

Baseline scenarios with "never reachable" expectations always use their full `timeout`; recovery-mode
expectations that are purely positive stop as soon as they hold. Variants can run in parallel with two runner
processes (`--variants uefi` and `--variants bios`, both with `--keep-peer`); summaries are file-locked.

## Limits

- Wake-on-LAN is emulated at the hub (it sees the magic packet and powers the QEMU VM on; tested with `wakeonlan`
  from a peer after a guest `poweroff`). No emulated NIC accepts `ethtool -s ... wol g`, so code that sets WoL must
  tolerate that failure in the lab, and a test cannot catch a machine that forgot to enable it.
- No real Tailscale. `mgmt0` stands in for it as the harness path; `link NAME mgmt down` removes it.
- SeaBIOS/OVMF are not the real machines' firmware: firmware boot-order quirks, Secure Boot (off here, shim runs
  in insecure mode) and BIOS settings (`box tune` BIOS work) are not covered.
- `i6300esb` stands in for `iTCO_wdt`; both are driven the same way by systemd.
- The hang fault starves userspace; it is not a kernel deadlock. A kernel-level hard lockup would need a
  module and is not modelled.
