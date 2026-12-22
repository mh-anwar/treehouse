# Remote recovery: a machine nobody has to touch

Goal: whatever breaks on a treehouse machine, it either fixes itself or another treehouse machine can fix it over
the network, and the owner hears about it within minutes. Nobody walks to the machine with a keyboard, as long as
it has power and its disk works.

The design is layered. Each layer assumes the one before it failed.

| Layer | What it does | Where |
|---|---|---|
| 1. Prevent | Before any restart (scheduled, after updates, net-guard's, a person's `reboot`), check the whole boot chain: every device the initramfs waits for exists, every fstab mount that must succeed has its device, GRUB's entries point at kernels, initramfs files and filesystems that exist, and `grub.cfg` parses. Repair what can be repaired (rebuild the initramfs, `update-grub`, mark a missing non-root mount `nofail`); refuse a scheduled restart that would definitely not come back, and tell the owner (low space, an unreadable image or a path that can't be checked is a note, never a refusal). Startup images are rebuilt one at a time (a lock), never while a mounted disk isn't the one fstab names (dracut would bake in the wrong one), and the previous kernel's image is rebuilt only when it is itself broken. `grub-install` is never run by itself; a stale GRUB install target is reported. The same check runs after every kernel install and whenever /etc/fstab, /etc/crypttab or /etc/default/grub change. | `sharedbox-recovery check` |
| 2. Never stuck | No boot can wait forever. Every stage has a deadline: the initramfs (10 min, longer while fsck runs), the rest of the boot (20 min to get reachable: the SSH server, the network step and Tailscale up, each where enabled, or every unit finished; only where GRUB counts attempts, else a slow start would restart for ever), an emergency or rescue shell nobody can type into (dracut `rd.shell=0 rd.emergency=reboot`; a deadline that survives `emergency.target`), a kernel panic (`panic=10` on the command line, so it counts before sysctl is read) and a hang (hardware watchdog, armed in the initramfs too). | dracut module, `sharedbox-recovery-deadline.service` |
| 3. Fall back | GRUB counts boot attempts in its environment block; a boot that gets reachable (see layer 2) clears the count. A restart before that moves to the next entry: 1 normal, 2 same kernel in safe mode (generic initramfs with every storage driver, no host-only device waits, fstab mounts other than / optional, fsck repairs), 3 previous kernel in safe mode, 4 rescue mode (safe mode, only network, SSH, Tailscale and treehouse's recovery parts started; treehouse-rescue.target doesn't start timers.target, so no scheduled restart runs there; after 6 hours with nobody logged in it restarts into a normal start), 5 initramfs rescue (a generic initramfs that brings up the network and a recovery SSH server without mounting the real system; only with recovery SSH on). Then it starts again at 1. A normal start (1) uses a default someone chose (GRUB_DEFAULT set to an entry, a saved entry, grub-reboot, GRUB_TOP_LEVEL); with nothing chosen (Ubuntu's GRUB_DEFAULT=0, or saved with nothing saved yet) it uses the newest kernel's own treehouse entry instead of whatever sorts first, so a hand-written broken first entry can't hold the machine at a kernel panic. A hand-written entry meant to be first needs GRUB_DEFAULT set to its id. A pinned kernel overrides all of it. Every boot part acts only while `treehouse.recovery=1` is on the kernel command line, so switching recovery off (RECOVERY=off or RECOVERY_BOOT=off, then the next heal or install) or removing treehouse makes copies left in startup images inert at once. A machine that came up on a fallback entry repairs what it can, tells the owner, and pins the previous kernel when the newest one failed twice. | `/etc/grub.d/0?_treehouse-*`, `sharedbox-recovery boot-ok` |
| 4. Reach it | Each machine runs a second, independent SSH server for recovery on its own port, with its own config (a broken `sshd_config` can't stop it), keys only, and only the other treehouse machines' recovery keys (root-held, one per machine, `from=` their addresses). The firewall lets that port in from the other machines' LAN and link-local IPv6 addresses and from Tailscale, nothing else. When Tailscale is down, peers find the machine on the LAN by its last LAN address, by its link-local IPv6 address (made from its MAC, so it works without DHCP or a router), or by MAC in the neighbour table. Its host key is pinned from the signed roster. Every recovery login is written to the event log and tells the owner. | `sharedbox-recovery-sshd.service`, `box recover` |
| 5. Watch each other | Before a restart a machine tells the others "back by HH:MM". Machines restart one at a time, each only after the one before it is back: a machine that announced a restart holds the others until it is online again, and once it is RESTART_OVERDUE_MIN (5) past its "back by" time and still offline, it stops the rest for the night (the watch sends the outage's one alert later). "Back by" is announced only right before the restart command, after agents were checked; a restart that then doesn't happen is withdrawn. A restart whose turn came only after a long wait re-checks agents and skips the night when they're mid-turn or the night's window has passed. A machine that drops off for any reason is probed (Tailscale, LAN, recovery SSH, initramfs rescue SSH), woken (Wake-on-LAN), repaired where the repair is safe and known (restart Tailscale, put back the recovery firewall rules, restart sshd when its config tests clean, restore the last known good network config), and reported to the owner. Only one machine reports each outage. | `sharedbox-recovery watch` (fed tick) |
| 6. Tell the owner | Alerts go to email and the owner's inbox (Telegram when linked) on every machine that can send, relayed between machines (a machine without mail asks one with mail), and to a "Machine trouble" T3 thread on the machine that runs the owner's T3, where an agent starts on the fix with `box recover`. A machine that is down is reported quietly: once per outage, by one machine, delivered once to the main machine's inbox (Telegram and the T3 thread are there); when the main machine is the one down, or doesn't take it, to the owner's phone through the standby when one is chosen (`box problems standby NAME`, off by default, see Security), else to the reporting machine's inbox and by email (no relay to every machine), and only after RECOVERY_ALERT_MIN (40) minutes, the time its own fallbacks take (the initramfs and boot deadlines and the fallback stages, about 30 minutes); a repair over recovery SSH is tried after RECOVERY_REPAIR_MIN (10). A machine that announced a restart is reported 40 minutes past its "back by". "Back" goes out only after such an alert. | `sharedbox-recovery alert`, `watch` |
| 7. Hardware | For the cases software can't reach (powered off and not answering Wake-on-LAN, firmware stuck): BIOS set to power on after power loss + a local-only smart plug per machine (hard power cycle from a peer), and optionally an IP KVM. See "Hardware" below. | owner's choice |

## Planned maintenance

Reinstalling a machine, moving it to another OS or opening it up must not set off alerts or have the others wake
and repair it. Before the work, on that machine: `box maintenance on [--hours N] [--why "..."]` (root, and other
tooling: `sharedbox-recovery maintenance on|off [--hours N] [--why W] [--json]`). While the mark is active the other
machines:
- never send the "is down" alert for it (so no "Machine trouble" thread either), never wake it (Wake-on-LAN, net-guard),
  never log in over recovery SSH to repair it;
- never wait for it or stop because of it in the restart gate (restarts one at a time) or the update gate.

A power hold (`box shutdown`, "turned off on purpose") already has the same effect. The marked machine's own
scheduled restart and nightly update also wait, like `box reboot hold`. With `--hours` the mark lasts exactly that
long (the work may take several restarts). Without it, it ends by itself: on the machine, once it started again
after the mark and stayed up 20 minutes; on the others, once they saw it offline for at least 5 minutes after the
mark (a one-minute flap doesn't count, and nothing is learned while their own Tailscale is down) and then online for
20 minutes without a break (a reinstalled machine has lost its mark); and in any case after 24 h (14 days at most).
`box maintenance off` ends it at once.

A machine that can't announce a mark itself (being reinstalled, running an older treehouse or another OS for a
while) gets one from a machine that stays up: `box maintenance on --machine NAME [--hours N] [--why W]` (root:
`sharedbox-recovery maintenance on|off|status --machine NAME [--json]`). It is stored where it was set
(`maintenance-others.json`), sent to the online machines as a signed `maintenance` request with `about`, and carried
in that machine's roster as `maintenance_for`; machines on older treehouse versions ignore it. It counts exactly like
a mark the machine set itself, and ends the same way: with `off`, at its end time, or (without `--hours`) once NAME
went offline after the mark and was back and stable for 20 minutes. With `--hours` a brief rejoin (a reinstalled
machine coming up under the same name for a few minutes) doesn't end it. `off` ends a mark from any machine,
whichever one set it: it publishes a clearing record later than the mark, and the newest record wins everywhere. A
mark (or its end) dated more than 5 minutes in the future is ignored. A machine still away when its mark ends gets
the usual RECOVERY_ALERT_MIN from then. Machines are found by their Tailscale address in BOXES: when a reinstall
gives one a new address, BOXES must be updated on every machine.

Where it lives: `/var/lib/sharedbox/recovery/maintenance.json` on the machine (`{"at", "until", "why", "cleared"}`,
epoch seconds; "cleared" when it was ended). It goes to the others twice: at once as a signed `maintenance` request
to the machines online, and in every signed roster as `maintenance` (the way power holds travel), so a machine that
was off learns it too. The others keep what they were sent in `maintenance-peers.json` and the marks active now in
`maintenance-view.json` (`{machine: until}`, read by net-guard).

**For other installers (e.g. NixOS).** An equivalent must: write the same mark before planned work (the simplest is
to keep treehouse's `sharedbox-recovery maintenance on --hours N` as the step that starts the work, or have the
installer's own deploy tool call it over SSH first). An install that takes a machine over (reinstalling it with
NixOS, say) should set the mark from a machine that stays up, `sharedbox-recovery maintenance on --machine NAME
--hours N` there, before wiping it. An equivalent must publish the mark to the other machines the same way (signed request
and roster field), and on the receiving side treat a machine with an active mark like one turned off on purpose: no
down alert, no wake, no remote repair, no waiting in restart or update coordination. The mark must end by itself
(back and stable, or its end time) so a forgotten one never silences a machine for good.

## Failure model

Each row: what goes wrong, how it is noticed, what happens by itself, and the remote path when that isn't enough.
"Peer" is any other treehouse machine.

| Failure | Detected by | Automatic recovery | Remote path |
|---|---|---|---|
| Initramfs waits for a device that no longer exists (stale host-only initramfs after a disk swap) | `check` before every restart, after every kernel install, on fstab change; at boot, the initramfs deadline | `check --repair` rebuilds the initramfs; at boot: dracut times out, reboots (no shell), GRUB boots safe mode (no host-only waits), `boot-ok` rebuilds the initramfs and tells the owner | recovery SSH in safe mode or rescue mode |
| fstab mount that can't succeed (wrong UUID, removed disk) | `check` (fstab device missing and not `nofail`) | `check --repair` adds `nofail,x-systemd.device-timeout=10s` (non-root only, backup kept); at boot: emergency mode -> deadline reboot -> safe mode treats every fstab mount but / as optional | recovery SSH |
| GRUB config points at a missing kernel/initramfs/UUID, or doesn't parse | `check` (`grub-script-check`, paths, UUIDs) | `update-grub`; refuse the restart if still wrong | recovery SSH |
| Bad kernel (panics, hangs, no driver for the root disk) | boot counter | `panic=10` + watchdog restart; GRUB moves to safe mode, then the previous kernel; after two failures the previous kernel is pinned until a newer one is installed | recovery SSH |
| Bad update breaks userspace (systemd, libc, sshd) | deadline (never reaches the running state) | safe mode, previous kernel, rescue mode | initramfs rescue SSH (stage 5): mount the disk, `chroot`, fix packages |
| Root filesystem corruption | fsck in the initramfs; deadline | safe-mode entries pass `fsck.repair=yes`; the initramfs deadline waits while fsck runs | initramfs rescue SSH |
| Network config broken (netplan, Wi-Fi, a standby feature) | net-guard (no gateway), peers (offline) | net-guard's steps (reconfigure, restart, USB re-plug, reboot); a restored last known good network config when the network stays down for NET_GUARD_RESTORE_MIN after a config change | recovery SSH over another link, or link-local IPv6 |
| Tailscale broken, logged out, expired | net-guard (Tailscale offline while the gateway answers), peers | net-guard restarts tailscaled; peers restart it over recovery SSH | recovery SSH over the LAN; a logged-out node needs a new auth key from the owner (alert says so) |
| Firewall misconfigured (ufw reset, a deny-all rule) | `sharedbox-recovery heal` (every 5 min) | puts back its own recovery rules at the top; alerts when the Tailscale allow rule is missing | recovery SSH (its rules are put back) |
| sshd broken (config error, disabled, removed) | `heal` (`sshd -t`, unit state), peers | restarts sshd only when its config tests clean (a removed openssh-server needs an agent: the recovery server uses the same binary) | recovery SSH server (own config, own unit) |
| Disk full | health check, `heal` | the usual cleanups (journal, apt cache, treehouse's own caches); /boot full is caught by `check` before the initramfs can be cut short | recovery SSH |
| Out of memory / overload | earlyoom, boxcap (existing) | kills the biggest job, never sshd/tailscaled/recovery SSH | recovery SSH |
| Kernel panic at runtime | `kernel.panic=10`, panic_on_oops, lockup panics | restart; the boot counter starts over | |
| Full hang (kernel alive, PID 1 not) | hardware watchdog (60 s, also in the initramfs) | hardware reset | |
| Full hang the watchdog misses, firmware stuck, power supply fault | peers (offline, no answer on any path) | Wake-on-LAN (existing) | smart plug power cycle; IP KVM |
| Power loss | peers | BIOS "power on after power loss"; Wake-on-LAN | smart plug |
| A bad treehouse update on every machine | nightly update's own after-check and rollback (existing) | machines update one at a time; the next waits while the one before is installing the new version and for 10 minutes after; one that broke it stops the rest, and so does every machine after it (each one that stopped says so). A machine that is off, in hackathon mode, not updating tonight or failed for its own reasons holds nobody, and the wait is bounded | recovery SSH |
| Every machine restarting at the same minute | | restarts are staggered (one at a time, `RESTART_STAGGER_MIN` apart, each waits for the one before) | |
| Nobody notices | peers | one alert, `RECOVERY_ALERT_MIN` (40) after a missed "back by" time or an unexpected drop, when the machine's own fallbacks didn't bring it back; nothing for a machine under planned maintenance | |

## Security

New things that listen: the recovery SSH server (TCP, `RECOVERY_SSH_PORT`, default 922: below 1024, so no account on the machine can take it) on the running system
and in the stage-5 initramfs. It listens only on private LAN IPv4, link-local IPv6 and Tailscale addresses (never a
global one), so it is off the internet even without a firewall; with ufw on, the port is let in only from the
other machines' addresses. Rescue mode starts the firewall like the normal system. The stage-5 image has no
firewall, so it takes IPv4 from the router and link-local IPv6 only (no global IPv6 address).

What a recovery login needs: a private key that exists only on the other treehouse machines (BOXES is the
allow-list), readable only by their root (`/etc/sharedbox/recovery/id_ed25519`, 0600), whose public half this
machine learned from the signed roster (the same trust as federation: ssh-sig over Tailscale, first contact
pinned). Each public key is installed with `from="<that machine's LAN, link-local and Tailscale addresses>"`
(link-local as `fe80::x%*`: sshd names a link-local client with its interface), `restrict,pty` and a forced
command. Passwords, keyboard-interactive, agent/port/X11 forwarding and other users are off. The forced command
(`login.sh`, plain sh so it works when Python is broken) writes the journal and the event log, then alerts the
owner and every other machine at once (so a session can't erase the only record), before the shell starts. What
was run is never recorded: pass secrets on stdin (`sharedbox-recovery ssh NAME cmd < file`), never in the command.

Trust this adds: root on one treehouse machine can get a root shell on the others. Federation already lets a
machine's root ask the others to power off and hand over the main role, and owners with passwordless sudo and
SSH between their machines already have this. It is opt-in (`RECOVERY_SSH=on`), because a shared machine with
different admins per machine may not want it.

The standby (`EMERGENCY_STANDBY`, lib/sbemergency.py) holds a copy of the Telegram bot's token and the owner's chat id in
`/etc/sharedbox/emergency/telegram.json` (0600, in a 0700 folder). No other machine gets one. Whoever is root on that
machine can write as the bot and read what people send it, so choose a machine the owner alone administers. Only the main
machine can choose it.
- **On the way:** root to root, in the signed requests the machines already use, inside Tailscale's encryption. The
  standby's website process passes the request on to root through a 0600 file that root deletes as it reads it.
- **Nowhere else:** not in logs, `box` output, machine records, agent history or backups (the folder is marked as a cache).
- **Off:** every machine is told, and the copy is deleted. One that is off keeps its copy until it is back and hears it:
  the main machine tries every 10 minutes for as long as it takes. A copy nobody renewed for 30 days is deleted by the
  standby itself. A machine that will never come back still has it on its disk: renew the bot's token then.

Alerts from other machines (the signed `alert` request) are data: their links are made unclickable, they get an
id namespace of their own (a peer can't pre-empt this machine's alert ids to silence them), at most 6 an hour per
machine, and the "Machine trouble" agent prompt never contains their words: only the kind of problem (a fixed list),
machine names checked against BOXES and the time. The agent reads the details itself and is told they may be wrong
or hostile. Alert files are readable by root and the owner's group only.

An attacker on the home LAN without a machine's recovery key:
- can connect to the recovery port only where the firewall lets the other machines' addresses in. Source
  addresses on a LAN can be spoofed (and a machine that is down can't answer for its own address), so the address
  checks only narrow who can try: the key is what's checked, and no password or keyboard-interactive auth is offered;
- can't impersonate a machine to a peer: host keys are pinned from the signed roster (`HostKeyAlias`), so a man in
  the middle is refused before any command is sent;
- can see that the port exists and the OpenSSH version, and can try to exploit sshd itself (the same exposure
  as the main sshd; the recovery server runs the distribution's OpenSSH with a minimal config);
- in stage 5 (a machine that couldn't start any other way) can reach the rescue SSH server from anywhere on the
  LAN subnet or link-local; still key-only;
- can send Wake-on-LAN packets (already true of any LAN).
With a machine's recovery key (root on a treehouse machine): a root shell on every other machine. Rotate by
deleting `/etc/sharedbox/recovery/id_ed25519*` there (heal makes a new one; the others pick it up from the next
roster).

Other limits on what one broken or hostile machine can do: an announced restart counts for at most an hour, and one that never returns stops the
others' restarts for at most 6 hours; the nightly update waits only for a machine on the same update channel with
automatic updates on that is installing that update right now, and one that doesn't answer is skipped; repairs never make /, /usr, /var, /home, /tmp, /srv or
/opt optional (data would land in the wrong place), and safe mode keeps /proc's options (hidepid). The boot
deadlines can be stretched by a process with fsck's or dpkg's name, by at most 2 hours.

The stage-5 initramfs contains the recovery SSH host key, authorized keys and (with treehouse's Wi-Fi config) the
Wi-Fi password. Initramfs files are root-only (0600), and the image is never built when /boot is FAT.

## Hardware

See the owner's recommendation in their notes; the short version for any install: set "power on after power loss"
in the BIOS (`box tune` does it where the BIOS can be written), use a smart plug that works without a cloud account
(local HTTP API) so a peer can power-cycle a machine that is fully stuck, and keep Wake-on-LAN on. An IP KVM
(PiKVM, JetKVM, GL.iNet Comet) is the only way to see the screen and type into the BIOS remotely.

## On NixOS

This implementation targets Debian/Ubuntu-style systems (GRUB with /etc/grub.d, dracut, ufw, netplan). On NixOS
the same failure model holds, but several layers come for free or must be written as NixOS configuration instead
of files edited at runtime (the system is rebuilt from configuration; /etc/grub.d, /etc/fstab and the initramfs are
generated by `nixos-rebuild`). Piece by piece:

| Piece here | NixOS equivalent |
|---|---|
| Pre-restart startup-chain check (`check`) | Mostly unnecessary: fstab, initrd and bootloader entries are generated together from one configuration, so they can't drift apart the way a hand-edited fstab and an old initramfs did. Keep a light check before a restart: `nix store verify` of the booted system's closure, the bootloader entry for `/run/current-system` exists, `/boot` (ESP) has space. Never edit fstab/initrd by hand on NixOS; fix the configuration and rebuild. |
| Boot fallback (GRUB counter, safe/previous/rescue entries) | Built in: every generation is a boot entry. Use systemd-boot's automatic boot assessment (`boot.loader.systemd-boot` with boot counting: entries named `+3` are tried 3 times, a boot that reaches `boot-complete.target` is marked good, a failed one falls back to the previous generation) or GRUB's generation menu with `boot.loader.grub.configurationLimit`. Mark good via `systemd-bless-boot.service` once the system is healthy. |
| No boot hangs forever (dracut `rd.shell=0 rd.emergency=reboot rd.timeout`, deadlines) | `boot.initrd.systemd.enable = true;` plus `boot.kernelParams = [ "panic=10" ]`; set `boot.initrd.systemd.emergencyAccess = false` and a `JobTimeoutSec`/`JobTimeoutAction=reboot-force` drop-in on `initrd.target` and `multi-user.target` (`systemd.targets.<name>.unitConfig`). The hardware watchdog: `systemd.watchdog.runtimeTime = "60s"` (also in the initrd via `boot.initrd.systemd.extraConfig`). |
| Staggered restarts, "back by", update one machine at a time | Not built in. `system.autoUpgrade` with `allowReboot = true` and a per-machine `dates`/`randomizedDelaySec`; the one-at-a-time rule and the "back by" announcement need the same small coordinator as here (it only needs the fleet's signed peer channel and `tailscale status`). Deploy tools like deploy-rs/colmena already roll out with automatic rollback if the new generation can't be reached ("magic rollback"), which covers bad configuration pushes. |
| Owner alerts, peers watching each other | Not built in; the watcher here is plain Python and runs unchanged as a systemd timer declared in the configuration. |
| LAN SSH fallback (second sshd, own port, fleet keys only, firewall rules) | `services.openssh` takes one config; run the second instance as its own `systemd.services.recovery-sshd` with an explicit config file, and open the port per source address with `networking.firewall.extraCommands` (or nftables rules) for the fleet's LAN/link-local addresses only. Keys: `users.users.root.openssh.authorizedKeys` is world-readable in the Nix store, so put the recovery keys in a root-only file outside the store (agenix/sops-nix, or written at activation). |
| Startup-image (initramfs) SSH, stage 5 | Built in: `boot.initrd.network.enable = true; boot.initrd.network.ssh = { enable = true; port = ...; hostKeys = [ "/etc/secrets/initrd/ssh_host_ed25519_key" ]; authorizedKeys = [...]; };` with the NIC's kernel module in `boot.initrd.availableKernelModules`. Host keys must live outside the Nix store; they are copied into the initrd, which on NixOS sits on the FAT ESP that any account can read, so use a dedicated initrd host key, never the system's own. Wi-Fi in the initrd needs `boot.initrd.systemd.network` plus wpa_supplicant packaged into the initrd; wired is much simpler. |
| Last known good network config | Built in: the previous generation is the last known good config; `nixos-rebuild test` applies without making it the boot default, and a rollback is `nixos-rebuild switch --rollback`. |
