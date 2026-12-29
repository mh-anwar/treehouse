# Remote recovery: a machine nobody has to touch

Goal: whatever breaks on a treehouse machine, it either fixes itself or another treehouse machine can fix it over
the network, and the owner hears about it within minutes. Nobody walks to the machine with a keyboard, as long as
it has power and its disk works.

The design is layered. Each layer assumes the one before it failed.

| Layer | What it does | Where |
|---|---|---|
| 1-3. Prevent, never stuck, fall back | The boot itself: startup files generated together from one configuration, a deadline on every stage, boot counting that falls back to the last good version, the rescue system, SSH in the initrd, the hardware watchdog. | treehouse's NixOS module ([docs/nixos.md](nixos.md), section 3) |
| 4. Reach it | Each machine runs a second, independent SSH server for recovery on its own port, with its own config (a broken `sshd_config` can't stop it), keys only, and only the other treehouse machines' recovery keys (root-held, one per machine, `from=` their addresses). The firewall lets that port in from the other machines' LAN and link-local IPv6 addresses and from Tailscale, nothing else. When Tailscale is down, peers find the machine on the LAN by its last LAN address, by its link-local IPv6 address (made from its MAC, so it works without DHCP or a router), or by MAC in the neighbour table. Its host key is pinned from the signed roster. Every recovery login is written to the event log and tells the owner. | `sharedbox-recovery-sshd.service`, `box recover` |
| 5. Watch each other | Before a restart a machine tells the others "back by HH:MM". Machines restart one at a time, each only after the one before it is back: a machine that announced a restart holds the others until it is online again, and once it is RESTART_OVERDUE_MIN (5) past its "back by" time and still offline, it stops the rest for the night (the watch sends the outage's one alert later). "Back by" is announced only right before the restart command, after agents were checked; a restart that then doesn't happen is withdrawn. A restart whose turn came only after a long wait re-checks agents and skips the night when they're mid-turn or the night's window has passed. A machine that drops off for any reason is probed (Tailscale, LAN, recovery SSH, initrd SSH), woken (Wake-on-LAN), repaired where the repair is safe and known (restart Tailscale, run net-guard's step), and reported to the owner. Only one machine reports each outage. | `sharedbox-recovery watch` (fed tick) |
| 6. Tell the owner | Alerts go to email and the owner account's inbox (Telegram when linked) on every machine that can send, relayed between machines (a machine without mail asks one with mail), and to a "Machine trouble" T3 thread on the machine that runs the owner T3, where an agent starts on the fix with `box recover`. A machine that is down is reported quietly: once per outage, by one machine, delivered to the main machine's inbox and configured email (Telegram and the T3 thread are there); when the main machine is the one down, or doesn't take it, to the owner account's phone through the standby when one is chosen (`box problems standby NAME`, off by default, see Security), else to the reporting machine's inbox and by email (no relay to every machine), and only after RECOVERY_ALERT_MIN (40) minutes, the time its own fallbacks take (the boot deadlines and falling back to the last good version, about 30 minutes); a repair over recovery SSH is tried after RECOVERY_REPAIR_MIN (10). A machine that announced a restart is reported 40 minutes past its "back by". "Back" goes out only after such an alert. | `sharedbox-recovery alert`, `watch` |
| 7. Hardware | For the cases software can't reach (powered off and not answering Wake-on-LAN, firmware stuck): BIOS set to power on after power loss + a local-only smart plug per machine (hard power cycle from a peer), and optionally an IP KVM. See "Hardware" below. | optional |

## Planned maintenance

Reinstalling a machine, moving it to another OS or opening it up must not set off alerts or have the others wake
and repair it. Before the work, on that machine: `box maintenance on [--hours N] [--why "..."]` (root, and other
tooling: `sharedbox-recovery maintenance on|off [--hours N] [--why W] [--json]`). While the mark is active the other
machines:
- never send the "is down" alert for it (so no "Machine trouble" thread either), never wake it (Wake-on-LAN, net-guard),
  never log in over recovery SSH to repair it;
- never wait for it or stop because of it in the restart gate (restarts one at a time) or the update gate;
- send it no new work: checks, Nix builds, agent sessions and test browsers that move by themselves go elsewhere. New
  work started on it moves away when another machine has room. What already runs there goes on: look before a restart.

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

Reinstalling a machine takes its mark away: set it from a machine that stays up (`--machine NAME`) before wiping it.

## Failure model

Each row: what goes wrong, how it is noticed, what happens by itself, and the remote path when that isn't enough.
"Peer" is any other treehouse machine.

| Failure | Detected by | Automatic recovery | Remote path |
|---|---|---|---|
| A version that doesn't boot (kernel, initrd, a missing disk, broken userspace) | boot counting, the stage deadlines, the health gate | falls back to the last good version (nixos.md 3.1); extra disks are `nofail` | initrd SSH, the rescue system |
| Root filesystem corruption | fsck in the initrd | `fsck.repair=yes`; the deadline | initrd SSH, the rescue system |
| A change that cuts the network, the firewall or sshd | `treehouse-switch`, the health gate | the version before is put back | initrd SSH |
| Network down at runtime (cable, router, Wi-Fi) | net-guard (no gateway), peers (offline) | net-guard's steps (reconfigure, restart, USB re-plug, reboot) | recovery SSH over another link, or link-local IPv6 |
| Tailscale broken, logged out, expired | net-guard (Tailscale offline while the gateway answers), peers | net-guard restarts tailscaled; peers restart it over recovery SSH | recovery SSH over the LAN; a signed-out node needs a new sign-in from the owner: the message has the link. The hourly check says so 21 days before it happens, and the other machines see that its sign-in ran out |
| Disk full | every minute: less than half the reserve is left | the reserve (2% of the disk, at most 4 GB, `DISK_RESERVE`) is let go, so T3 can save and start again; a problem names what grew; the usual cleanups run at once | recovery SSH |
| A data drive missing or full | hourly check, against `dataDisks` | the machine starts without it (`nofail`); a problem says that its files now land on the main disk | |
| Restarts at night, but asks for a passphrase | hourly check | a problem, before it happens | early-boot SSH takes the passphrase |
| Lid closed, sleep key, a desktop that suspends | | off: a machine never sleeps unless `machine.allowSleep` is on | |
| Programs that wait for a dead drive | the same thread waiting for 10 minutes without being woken once | none: they can't be stopped; a problem | restart |
| Out of memory / overload | earlyoom, systemd-oomd, heavy.slice | stops the biggest job, never sshd/tailscaled | recovery SSH |
| Kernel panic at runtime | `kernel.panic=10`, panic_on_oops, lockup panics | restart | |
| Full hang (kernel alive, PID 1 not) | hardware watchdog (60 s, also in the initrd) | hardware reset | |
| Full hang the watchdog misses, firmware stuck, power supply fault | peers (offline, no answer on any path) | Wake-on-LAN | smart plug power cycle; IP KVM |
| Power loss | peers | BIOS "power on after power loss"; Wake-on-LAN | smart plug |
| A bad treehouse update on every machine | nightly update's own after-check and rollback | machines update one at a time; the next waits while the one before is installing the new version and for 10 minutes after; one that broke it stops the rest, and so does every machine after it (each one that stopped says so). A machine that is off, in hackathon mode, not updating tonight or failed for its own reasons holds nobody, and the wait is bounded | recovery SSH |
| Every machine restarting at the same minute | | restarts are staggered (one at a time, `RESTART_STAGGER_MIN` apart, each waits for the one before) | |
| Nobody notices | peers | one alert, `RECOVERY_ALERT_MIN` (40) after a missed "back by" time or an unexpected drop, when the machine's own fallbacks didn't bring it back; nothing for a machine under planned maintenance | |

## Security

New things that listen: the recovery SSH server (TCP, `RECOVERY_SSH_PORT`, default 922: below 1024, so no account on the machine can take it) on the running
system, off unless `RECOVERY_SSH=on` (NixOS machines have SSH in the initrd and the rescue system instead). It listens only on private LAN IPv4, link-local IPv6 and Tailscale addresses (never a
global one), so it is off the internet even without a firewall.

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

The standby (`EMERGENCY_STANDBY`, lib/sbemergency.py) holds a copy of the Telegram bot's token and the owner chat id in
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
or hostile. Alert files are readable by root and the owner account's group only.

An attacker on the home LAN without a machine's recovery key:
- can connect to the recovery port only where the firewall lets the other machines' addresses in. Source
  addresses on a LAN can be spoofed (and a machine that is down can't answer for its own address), so the address
  checks only narrow who can try: the key is what's checked, and no password or keyboard-interactive auth is offered;
- can't impersonate a machine to a peer: host keys are pinned from the signed roster (`HostKeyAlias`), so a man in
  the middle is refused before any command is sent;
- can see that the port exists and the OpenSSH version, and can try to exploit sshd itself (the same exposure
  as the main sshd; the recovery server runs the distribution's OpenSSH with a minimal config);
- can send Wake-on-LAN packets (already true of any LAN).
With a machine's recovery key (root on a treehouse machine): a root shell on every other machine. Rotate by
deleting `/etc/sharedbox/recovery/id_ed25519*` there (the next boot or update makes a new one; the others pick it up from the
next roster).

Other limits on what one broken or hostile machine can do: an announced restart counts for at most an hour, and one that never returns stops the
others' restarts for at most 6 hours; the nightly update waits only for a machine on the same update channel with
automatic updates on that is installing that update right now, and one that doesn't answer is skipped.

## Hardware

For any install: set "power on after power loss" in the BIOS (`box tune` does it where the BIOS can be written), use a smart plug that works without a cloud account
(local HTTP API) so a peer can power-cycle a machine that is fully stuck, and keep Wake-on-LAN on. An IP KVM
(PiKVM, JetKVM, GL.iNet Comet) is the only way to see the screen and type into the BIOS remotely.

## Delayed notifications

The machine handling an outage sends email when SMTP is configured. Emergency health alerts also reach the inbox
when email works. The Telegram bot retries failed cards, even across a restart. A failed long poll does not stop
outgoing alerts. Before processing a reply, the bot saves its update number so a restart cannot launch the same
request twice. If the bot stops between that write and handing the request to T3, check the thread before resending.

Temporary SMTP failures leave up to 64 owner alerts of at most 64 KiB each in a root-only queue for 24 hours.
The health sampler retries one due message per minute with increasing delays up to one hour. Delayed mail includes
the original alert time. Changing the mail destination discards old deliveries. A retry uses the original Message-ID
and never starts work. If SMTP accepted a message but lost the acknowledgement, a duplicate copy may arrive.
Mail tests, personal messages and routine reports stay out of the queue. With neither channel configured, use
the treehouse inbox. A machine that stays offline cannot deliver its own queue.
