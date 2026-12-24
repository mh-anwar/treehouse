# Successor rule for machines

The Successor rule automatically moves the main role to another machine if the main machine stops answering,
all the way down to the last surviving machine (`birchbox -> oakbox -> elmbox -> ashbox`). It is **off by default**.
Copying chats and projects between machines (`box copies`) is a separate setting and also **off by default**.

## How authority and safety work (`lib/sbsuccessor.py`)

1. **One outside witness decides.** Only the outside witness grants the main role via a single conditional write
   (CAS) on `{epoch, main, members, counter}`. There is no custom voting quorum or shrinking electorate.
   - **Cloudflare Worker + SQLite Durable Object** (`share/witness/worker.js`): stores only that one small record,
     zero user names, zero chats, and zero secrets.
   - **Standalone Linux host** (`lib/sharedbox-witness`): stdlib Python HTTP server speaking the exact same signed
     protocol for installs without Cloudflare.
2. **Timing inequality (all on `CLOCK_BOOTTIME`, never wall-clock):**
   - Main permit: `7 min` (`420 s`) counted from *sending* a renewal.
   - Fence stop bound: `90 s` (`STOP_S`) enforced by both `sharedbox-successor` and an independent systemd transient
     dead-man timer, alongside systemd's 60 s hardware watchdog.
   - Takeover wait: `10 min` (`600 s`) measured on both the witness's clock and the candidate's own monotonic clock.
   - `(420 + 90) * 1.005 = 512.55 s < 600 * 0.995 = 597.0 s` (84 s safety margin).
3. **Proof of previous reply:** every renewal echoes the witness's previous reply token so a main machine on a
   one-way network partition (can send, cannot receive) cannot keep blocking a takeover.
4. **Role and data are separate ("homes"):**
   - **With copies off (default):** accounts, invites, the website, phone alerts, and `--follows-main` servers move.
     Your T3 chats, projects, and running agents stay on their home machine and are never stopped, fenced, or held
     back when that machine returns.
   - **With copies on (opt-in):** only verified copies move; a missing or unplugged copy drive never blocks a role
     takeover.
5. **Arming fails safe with older system versions:** arming writes `BOX_ROLE=secondary` to `/etc/sharedbox/sharedbox.conf`
   and keeps the live role in `/var/lib/sharedbox/successor/authority.json`, so booting an older generation always
   starts safely as secondary.
6. **Peer-confirmation fallback (when the witness is unreachable):** the main machine may continue while *every*
   other member confirms it, protected by the durable own-promise rule (a machine never acts as main until 10 min
   after last confirming another machine, or after boot unless resuming its own acting epoch).
7. **Without a witness:** no automatic takeover happens; the owner gets one alert and a manual takeover button
   (`box successor take --i-switched-it-off`), marked as `forced: true` in the record.

## Dynamic ranking

When a takeover is needed, eligible machines (not excluded, not in maintenance or held, unlocked role, fresh small
records, compatible version, enough free disk) are ordered by:
1. Owner preference (`box successor prefer NAME`)
2. Usable copy (only when copies are on)
3. Free disk room
4. Machine name

Ranking never moves the role off a living main machine; it only decides who goes first when the main machine dies.

## Trusting the witness

Install its public signing key on each machine before watch mode or activation. Use an OpenSSH allowed-signers
file at `/etc/sharedbox/successor/witness_signers` with identity `witness`, namespace `treehouse-successor`
and the verified `ssh-ed25519` public key. Both implementations return OpenSSH signatures. Never trust a
key just because it is in the reply. A missing key, an unsigned response or a signature mismatch cannot grant
a lease. Confirm the witness is bootstrapped with the correct members and has the same key after a restart
before giving it control. A successful local test does not establish that the remote witness is configured.

## Commands

```bash
box successor                              # status, main machine, dynamic takeover order
box successor watch                        # watch-only mode: logs what it would do, never switches
box successor on --witness URL             # arm automatic takeover with an outside witness
box successor off                          # turn off the Successor rule
box successor prefer|exclude|allow NAME    # shape the takeover order
box successor test                         # read-only readiness check across machines
box successor take --i-switched-it-off     # emergency manual takeover without a witness
box copies                                 # show whether chat/project copying is on or off
```
