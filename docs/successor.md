# Successor rule for machines

**Off by default.** Watch mode measures outages without changing roles. Automatic takeover is experimental
and covers a dedicated public T3 for the site account and one prepared standby. It does not move personal
T3 homes, project directories, credentials for coding tools, or running processes. Keep real groups in watch
mode pending a drill with the actual tunnel, sign-in and T3 release.

## Run a watch for several days

1. Install the same revision on all linked machines. Check `box machines check` for missing keys and
   confirm the current main. A new member starts unarmed. Upgrades keep local choices.
2. With approval to update Cloudflare, run `box successor setup` on the main. This **deploys** the bundled
   Worker and updates membership. Preserve the existing Durable Object and its signing key. An older Worker
   without request binding cannot be used. For a compatible, already deployed referee use
   `box successor setup --witness https://witness.example.net` instead, replacing the example URL.
   This still updates registration. Skip setup when already registered with the current code and key.
3. Run `box successor watch` on the main. Wait for signed roster sync, then check `box successor` on
   each linked machine. All should report watch mode, the same main and recent contact without errors.
   Check `box successor test --json` and `box copies status --json` on the intended standby. A watch can
   measure silence without a usable copy. The test lists missing prerequisites and says automatic takeover is off.
4. Check the counts of missed permits and possible takeovers each day and after a planned restart. Inspect
   `/var/lib/sharedbox/successor/watch.jsonl` for timestamps and errors. Stop with `box successor off`
   on the main and verify the others follow. Watching never authorizes a managed promotion.

The main sends two requests every 30 seconds and each follower sends one every 15 seconds. Budget about
5,760 requests per machine per day plus retries, or 28,800 for five machines. One SQLite Durable Object
awake all day at 128 MiB uses about 10,800 GB-s. On [Workers Free](https://developers.cloudflare.com/durable-objects/platform/pricing/)
the daily allowances are 100,000 requests and 13,000 GB-s. Expect no added charge within all account limits.
Check actual usage including other Workers and SQLite reads and writes. Exceeding free limits can interrupt
the watch. The referee sees machine codes, public keys, network metadata, times and role state. No chats or
tunnel credentials are sent. Watch mode alone does not enable history transfers.

## Isolated takeover drill

Run `nix build .#checks.x86_64-linux.successor --no-link -L`. The three guests use real signed requests,
systemd, the public gate and SQLite recovery. Only the guest package has shortened times. A local verifier,
a small T3-like writer and a tunnel stand-in replace external services. The separate standby VM test covers SSH transfer.

For a disposable group, configure the same public URL, tunnel credentials, Access audience, team domain,
owner emails and T3 release on both machines. Provision secrets locally through a trusted channel. No secrets
are copied by Successor. Keep the standby tunnel stopped. Set a dedicated `OWNER_SITE_T3` port and home on
each, distinct from personal T3. Only the main needs an existing site history. Remove any previous auto-start
for this dedicated writer and stop it before switching control. Leave personal servers alone. Check the
standby has a fresh successful `box copies enable birchbox` transfer and drill, replacing birchbox with the main.
Allow space for two saved generations and a new recovered home. Check the group is watching first.

Run `box successor on` on the standby first, then on the main, as the site account. The standby waits for
a signed indication that the main has entered permit control. Each machine stores a secondary static role.
A clean stop of the main daemon announces up to an hour of planned downtime. A successful renewal cancels it.
If the notice cannot reach the referee, the ordinary ten-minute silence rule applies. A complete referee outage
stops the public writer after seven minutes and prevents any replacement until contact resumes.

After a takeover check `box successor` on both machines. It reports copy age at takeover and warns about
untransferred work. The returning machine checks the database and its write-ahead log for changes since
the capture. File times can flag housekeeping as well as new messages. Every restore has a new home. Compare later work on the former main manually. It stays
secondary, with no automatic failback or second transfer in the other direction. This is a single handoff.
The active mode refuses a local switch back to an unconditional main. To dismantle a drill, isolate both
guests, stop the daemon and role services on both, verify the writers and tunnel are down, then discard the
guests. Never recover by starting another copy while the old writer might still be running.

## How authority and safety work (`lib/sbsuccessor.py`)

1. **One outside witness decides.** Only the outside witness grants the main role via a single conditional write
   (CAS) on `{epoch, main, members, counter}`. There is no custom voting quorum or shrinking electorate.
   - **Cloudflare Worker + SQLite Durable Object** (`share/witness/worker.js`): stores only that one small record,
     zero user names, zero chats, and zero secrets. Machines are codes made from their roster keys, never names.
   - **Standalone Linux host** (`lib/sharedbox-witness`): stdlib Python HTTP server speaking the exact same signed
     protocol for installs without Cloudflare.
2. **Timing inequality.** Each machine measures elapsed time with `CLOCK_BOOTTIME`. The Linux witness uses
   the same clock, starting a fresh wait after a restart. The hosted witness uses its own clock.
   - Main permit: `7 min` (`420 s`) counted from *sending* a renewal.
   - Each permit gets its own suspend-aware systemd timer. An earlier timer leaves a renewed permit alone.
     The stop check gives all role services together 90 seconds, including time waiting for the lease lock.
     The tunnel and Telegram receive stop requests before any user folders are scanned. A separate process
     gets at most ten seconds for discovery. Failure to enumerate or verify stops fails the check.
     A separate supervisor checks the public T3 permit every second and kills the entire service group on
     expiry even if the system manager stalls. This assumes the kernel is running and schedules the supervisor.
     A frozen machine or a kernel stuck in disk I/O still needs an independent hardware watchdog.
   - The witness stores a minimum wait of ten minutes, or the longer wait chosen during setup. A standby may wait
     longer locally. Neither setting lengthens the permit. Both clocks must have seen enough silence.
     Repeating setup updates the shared wait. An older witness record defaults to ten minutes.
   - `(420 + 90) * 1.005 = 512.55 s < 600 * 0.995 = 597.0 s` (84 s safety margin).
3. **Proof of previous reply:** every renewal echoes the witness's previous reply token so a main machine on a
   one-way network partition (can send, cannot receive) cannot keep blocking a takeover.
4. **Role and data are separate ("homes"):**
   - **With copies off (default):** a standby cannot automatically take over.
     Your T3 chats, projects, and running agents stay on their home machine and are never stopped, fenced, or held
     back when that machine returns.
   - **With copies on (opt-in)** the experimental handoff requires a successful local restore drill before
     asking the witness for a new epoch. A failed drill leaves the standby in place.
5. **Arming fails safe with older system versions:** arming writes `BOX_ROLE=secondary` to `/etc/sharedbox/sharedbox.conf`
   and keeps the last decision in `/var/lib/sharedbox/successor/authority.json`. The website and bot also require
   an unexpired permit in `/run/sharedbox/main-lease` for the same machine and epoch. A renewal after a stop
   starts enabled services again. Older generations reading only the static setting start as secondary.
6. **Peer-confirmation fallback (simulation only).** the main machine may continue while *every*
   other member confirms it, protected by the durable own-promise rule (a machine never acts as main until 10 min
   after last confirming another machine, or after boot unless resuming its own acting epoch).
7. **Without a witness:** no automatic takeover happens. With the rule off there is a manual takeover command
   (`box successor take --i-switched-it-off`), marked as `forced: true` in the record.

## Checking the saved T3 history

`box successor test` checks the local SQLite snapshot prepared for backup by the owner account.
When the public site uses a separate T3 home, it checks that copy. The check runs as the account,
opens the file read-only and requires a self-contained database containing at least one conversation
with a message in an existing project. It rejects a changed file, an incomplete or unreadable database,
and a copy older than two configured backup intervals. An idle database may be older because the backup
skips unchanged files. A fresh installation without conversations will report an empty or missing copy.

When the site owner runs `box successor test`, the database scan runs outside the privileged request
queue and has up to 15 minutes. The command reads machine status again after the scan. A change of main,
epoch, mode or scheduled capture invalidates the result. The age check includes time spent scanning.
An interrupted or unfinished check cannot mark the standby ready. Other administrator accounts use the
shorter privileged check. Neither path changes the lease or takes over a role.

The ordinary backup result is under `status.t3_snapshot` in the JSON response. On a standby with a
recent transfer, `status.standby_check` describes the local copy of the main machine's history.
A state of `busy` means another transfer or recovery holds the lock. A state of `timeout` means the
scan ran out of time. Both require a new check before relying on that copy.

The local backup check covers only the saved history on
this machine. It cannot prove the snapshot reached another machine, that the projects are present there,
or that a standby has the correct history. Ordinary status and the periodic watch do no database scan.

## Saving and recovering T3 history for the site owner account on a standby

An agent for the owner account runs these on the standby. Replace `oak` with the linked main machine's name.

```sh
box copies fetch oak
box copies check oak --json
box copies rehearse oak --json
box copies recover oak --json
```

Each refresh checks the main this standby follows and retains the prior verified generation.
Missing conversation or message IDs stop replacement, even after intentional pruning.
For an extended outage the owner can use `box copies recover-older oak` for the latest copy or
`box copies recover-previous oak` for its predecessor. These allow stale history, report its age
and keep integrity checks. Inspect the separate restored home before use. Recent work may be absent.

Only `fetch` needs the source online. It asks the site owner account there for a fresh SQLite
online backup, including committed changes still in the write-ahead log. The main machine calculates
the checksum while sending the snapshot. The standby waits for the checksum, the end of the stream
and successful SSH exit before publishing. If either machine uses the older transfer format, the
main machine reads the snapshot once more to put the checksum at the start. Both machines need
`box copies`, each other's Tailscale addresses in `BOXES`, and working SSH with a known host key.
The standby needs Linux user extended attributes for the saved checksum and capture time.

A current main sends one history at a time. With a WAL database, a SQLite shell that supports
`sqlite_dbpage` and a standby that verifies the complete snapshot, the main streams logical pages
from one read transaction. It checks for conversations and sends committed pages in order.
New messages can arrive during the transfer and belong to the next snapshot. The main needs
no second database file. The standby still needs room for the full incoming database.

The transaction can delay reuse of the write-ahead log. Even during a network stall, the sender
checks about once a second for more than 256 MiB of log growth, less than 1 GiB of free space
on the source drive or replacement of the live file. Any of those conditions stops the transfer.
These are sampled thresholds. Rapid writes can cross them between checks.

Older installations, rollback journals and systems missing the SQLite page reader use the
staged online backup. This path needs space for a full copy on the main. Both paths stop
on a closed SSH output or the 30-minute transfer deadline. No settings change is needed on
a fresh installation, when joining a group or during a rolling upgrade.

Treehouse marks temporary outgoing, incoming and rehearsal directories so a simultaneous
automatic backup skips their contents. Saved generations and recovered homes remain eligible
for backup.
The standby always verifies the stored bytes and checks the database before replacing a saved copy.
The copy is private to the account and can contain sensitive data. Use a trusted standby.

A failed transfer, a checksum mismatch, insufficient space, an older capture or fewer conversations
leaves the previous copy in place. `check` rechecks the saved database, source name, time and checksum.
`rehearse` restores into a disposable private home, tests an SQLite write transaction, rolls it back,
rechecks the database and removes the temporary home. It never starts T3.
`recover` performs the same file checks and makes a new private home under
`~/.treehouse-standby/oak/recovered-*/`, with the database at `.t3/userdata/statev2.sqlite`.
Each recovery gets its own folder. The standard check, rehearsal and recovery commands reject a copy
older than two local backup intervals. Only the explicit older recovery commands waive that age limit.

### Automatic refresh on one standby

On the trusted standby, the owner account's agent uses `box copies enable oak` to select the linked
main machine and `box copies disable` to stop new transfers. For a machine configured directly,
set both values on the standby. Here the standby's linked name is `elm`.

```ini
SUCCESSOR_COPIES=on
SUCCESSOR_STANDBY=elm
```

The command asks for the first transfer immediately if due. Direct configuration takes effect on
the next ten-minute maintenance pass. The main machine's Machines tab shows recent signed reports
and the age of the copy used for the last restore test. Only the named secondary
can pull automatically. It must see a single main machine in the signed records, with a fresh record
from that machine and no pending handover. The source rechecks its role. Both ends run the database
and SSH work as their own site owner accounts. Installing, joining or upgrading without these two
settings leaves the schedule off. Turning copies off stops new transfers and leaves saved files alone.

Before planned work on the main, the site owner can request an extra copy and restore test
with `box copies refresh` on the configured standby. It takes no source name. It uses the same
signed machine list, refuses overlapping work and waits at least 20 minutes after the previous attempt finishes.
A successful request means the job started. Check `box copies status --json` for a new `saved`
time and a passing drill with the same capture time before relying on it.

The standby refreshes at the local backup interval, measured from the start of a successful copy.
A failed or busy transfer leaves at least 20 minutes of quiet time after it ends. If a worker
disappears without reporting a result, the quiet time begins at the deadline recorded when it started.
For jobs already running before the upgrade, that deadline is 35 minutes after launch.

The connection closes after 30 minutes. The standby allows another 15 minutes to check the
received history and a further 15 minutes when a writable restore test is due. The service has
a 63-minute limit including startup and reporting. A connection timeout and an overall job
timeout have separate status messages. Check the latest successful capture before relying on a
standby, even if a new file is present. An interrupted restore test can leave a file without a
completed report.

A scheduled test compares the restored database with the checksum from the same transfer before
opening it for writing. After rolling back the test write it verifies the checksum and runs the
full database check again. The next transfer can reclaim marked scratch space left by a killed
worker while holding the same lock. Unrecognized directories and recovered homes are left alone.

The standby continues to report the original capture time when a transfer takes a long time.
The standby relays failures to the main machine with a local
mail or inbox fallback, at most once per day while a failure continues. `box copies status --json` on
the standby shows the latest attempt and last successful capture time. Use `box copies check oak` to
recheck the file itself.

The first successful scheduled transfer also performs a temporary restore drill. This applies to
existing standby installations after an upgrade. A switch of the main machine starts a new drill.
After a pass, the next drill runs on the first successful scheduled transfer at least 24 hours later.
The transfer and drill share one lock. If a manual operation already holds it, the schedule reports
`deferred` and retries after at least 20 minutes. A failed transfer skips the drill entirely.

A failed drill keeps the verified transfer, sends an alert and retries the drill after the next
successful scheduled transfer. In `box copies status --json`, `refresh.state` describes the transfer.
The optional `refresh.drill` has an `ok` boolean and a `capture` time in Unix seconds identifying the
scheduled copy tested. It can be older than `refresh.saved` when a later transfer has not been drilled.
Manual rehearsals leave the scheduled report alone.

The signed machine roster includes only the copy source, capture time, installed T3 version, free
space, whether the role is fixed and the optional drill result. Every account that can read the roster can see these details.
`box successor test --json` shows recent reports under `status.standby_histories`. Reports expire
after 30 minutes without a fresh roster, or when the capture exceeds two local backup intervals.
A missing or failed drill appears in the readiness issues. A drill older than one day plus one local
backup interval no longer counts as recent.
On the selected standby the test checks the transferred history as the owner account instead of
checking the standby's unrelated T3. An old successful transfer can remain usable during a source
outage, until its age limit. Neither the report nor a passing drill grants permission to serve traffic.

Outside an armed handoff recovery requires an explicit request. Copies alone do not change the public site, start T3, transfer
project files, restore external credentials or move running agents. A database check cannot prove that
those projects, accounts or services are ready.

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

**Upgrade the witness and machines together.** Keep automatic operation disabled. Update the standalone
witness or redeploy the Worker, retain its signing key and authority record, then update all linked machines.
An old client cannot send a bound request and a new client refuses an unbound answer. Expect watch errors
while versions differ. Run `box successor test` on each machine after the watch resumes.

**Request and boot identity.** Every signed operation includes a fresh random request ID, the sender's
machine code, the endpoint and the boot ID. Both witnesses check these fields and sign them into each
answer. A client checks the signature and requires the entire identity to match the outstanding request.
A previously signed grant cannot extend a later request's permit. Public health checks never grant a role.

**A lost reply or reboot.** A renewal has to echo the last reply token. A machine without that token
gets a fresh challenge and must echo it before the witness extends its permit. Changing the boot ID
alone never counts as a renewal.

## Watching first (`box successor watch`)

The main machine reports in, and the others note each time they would have taken over (`/var/lib/sharedbox/successor/watch.jsonl`,
`box successor` counts them). Roles, services and settings stay as they are, and the role still comes from `BOX_ROLE`. Linked
machines start and stop watching with the main one. Arming (`box successor on`) is never passed on: it is a command on each machine.

## Commands

```bash
box successor                              # status, main machine, dynamic takeover order
box successor setup [--witness URL]        # on the main machine: install or update the witness, register the machines
box successor watch                        # watch-only mode: logs what it would do, never switches
box successor off                          # stop watching
box successor on                           # isolated drill only, standby first
box successor prefer|exclude|allow NAME    # shape the takeover order
box successor test                         # read-only readiness check across machines
box successor take --i-switched-it-off     # only with Successor off and the old main confirmed off
box copies                                 # show how to save T3 history on a standby
```
