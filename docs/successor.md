# Successor rule for machines

**State: watching only.** `box successor on` is refused until the armed mode is finished: services have to start again when a
permit is renewed after an outage, a returning former main machine has to be fenced, the role has to end with the permit, and all
machines have to use the wait time the witness stores. What follows describes the design.

The Successor rule automatically moves the main role to another machine if the main machine stops answering,
all the way down to the last surviving machine (`birchbox -> oakbox -> elmbox -> ashbox`). It is **off by default**.
Copying chats and projects between machines (`box copies`) is a separate setting and also **off by default**.

## How authority and safety work (`lib/sbsuccessor.py`)

1. **One outside witness decides.** Only the outside witness grants the main role via a single conditional write
   (CAS) on `{epoch, main, members, counter}`. There is no custom voting quorum or shrinking electorate.
   - **Cloudflare Worker + SQLite Durable Object** (`share/witness/worker.js`): stores only that one small record,
     zero user names, zero chats, and zero secrets. Machines are codes made from their roster keys, never names.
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

## Setting up the witness (`box successor setup`)

Run it on the main machine. It turns nothing on:

1. Installs `share/witness/worker.js` on the Cloudflare account of the public site. It uses
   `/etc/sharedbox/cloudflare-workers-token` (permission: Account, Workers Scripts, Edit), else the site's own token.
   With `--witness URL` it uses a witness run elsewhere instead (`lib/sharedbox-witness`); the command prints the lines its
   `allowed_signers` file needs.
2. Fetches the witness's public key over HTTPS once and keeps it in `/etc/sharedbox/successor/witness_signers`. From then on
   every reply must carry that key's signature. A different key at the same address is refused, never replaced.
3. Registers every linked machine by its code and roster key, with a one-time password that is removed again.

Run it again after linking another machine; until then `box machines check` names it as missing. The main machine's signed roster carries the witness's address and key, so the
others trust the same one within minutes.

**What the witness knows:** codes, which code is the main machine, counters and times. `/health` is public and only says whether
machines are registered; `/view` answers registered machines.

**A lost reply:** a renewal has to echo the last reply. When that reply got lost, the witness refuses once and sends a new token,
without counting the machine as heard from; echoing that token renews. A machine that can send but not receive never gets it.

## Watching first (`box successor watch`)

The main machine reports in, and the others note each time they would have taken over (`/var/lib/sharedbox/successor/watch.jsonl`,
`box successor` counts them). Roles, services and settings stay as they are, and the role still comes from `BOX_ROLE`. Linked
machines start and stop watching with the main one. Arming (`box successor on`) is never passed on: it is a command on each machine.

## Commands

```bash
box successor                              # status, main machine, dynamic takeover order
box successor setup [--witness URL]        # on the main machine: install or update the witness, register the machines
box successor watch                        # watch-only mode: logs what it would do, never switches
box successor on --witness URL             # arm automatic takeover with an outside witness
box successor off                          # turn off the Successor rule
box successor prefer|exclude|allow NAME    # shape the takeover order
box successor test                         # read-only readiness check across machines
box successor take --i-switched-it-off     # emergency manual takeover without a witness
box copies                                 # show whether chat/project copying is on or off
```
