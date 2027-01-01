# Keeping a shared Dream group available

This optional module extends [Successor](successor.md) for a group with one
gateway, a coordinator and one socket-activated Dream worker per Linux account.
It depends on the separate Dream group and Access gateway modules. Installing
Treehouse alone does not install Dream. An omitted or empty roster changes
nothing, including on upgrades and fresh joins.

## Prepare and watch

1. Install the same Dream release and this Treehouse version on both machines.
   Match the group logins, account IDs, Linux accounts, home paths, gateway
   bindings and roster. Prepare the same public URL, tunnel and Access policy on
   both machines. Leave the standby connector stopped. The existing gateway must
   check the local permit on every connection. No tunnel credentials, provider
   logins, SSH keys or Access configuration travel with a copy.
2. Provision host-key-checked, noninteractive SSH between corresponding
   accounts in both directions over the configured machine addresses. The
   scheduler runs the local client and the remote reader as the member.
   A missing key affects just that member. Granting unrestricted SSH lets that
   account run commands on its peer. Use existing trusted links.
3. Import `nix/dream-successor.nix` beside the Dream module on both machines
   and set `services.dream-successor.members = config.services.dream-coding.members;`.
   Keep the initial main primary and the standby secondary. Both role and
   successor mode must be adjustable. Rebuild in a maintenance window because
   adding the guard changes how the gateway and worker units start. Verify the
   gateway on the main and closed sockets on the standby. Update both rosters
   together whenever anyone joins or leaves.
4. With a registered, compatible referee and its trusted key already in place,
   use `box successor watch` on the main. Confirm `watch` on the linked standby
   with `box successor`. Watching sends signed observations and copies private
   histories to the enrolled standby. It never grants a permit or moves a role.
   The standby checks every ten minutes. Use `box successor test` there and
   review the verified count, oldest age and any simulated stops or takeovers
   for several days. The warning that automatic takeover is off is expected.
   Check the refresh service journal for failed accounts.
5. Leave both machines watching until the owner decides to activate. Activation
   uses `box successor on` on the main first, then on the prepared standby.
   Expect a brief gateway restart. A standby can serve a partial group if at
   least one fresh history passes. Check the count before arming. Never remove
   the guard from an armed machine or start a second Dream writer by hand.

## What moves

The member process reads a consistent SQLite snapshot, including committed WAL
pages. Unchanged database and journal identities on the source and an unchanged
verified file on the receiver permit an idle refresh without a database scan.
A changed database requires reading the logical snapshot, even when only a few
blocks cross SSH. The WAL reader yields when the drive stalls. Other journal
modes use a temporary SQLite backup. Only changed 1 MiB blocks plus metadata
cross the link. The standby reconstructs a complete file and checks its digest,
SQLite health, conversations, continuity and write access before publication.

Allow room for the current copy, its predecessor and an incoming file per
member, plus preserved homes and older generations. A refresh is due after the
configured backup interval (normally one hour). A candidate rejects copies
older than twice that interval. One account runs at a time with a three-minute
limit. A failed account keeps its last verified copy. If that expires, its
socket stays closed. A slow account can delay the next one by the timeout.

On a local pipe with a synthetic 2,145,062,912-byte WAL history, the first
verified copy took 13.94 seconds and sent 2,145,062,912 database bytes. After
one message it took 11.79 seconds and sent 1,048,576 database bytes. These
figures exclude SSH, network latency and the block index. Watch adds signed
referee requests and SSH traffic. Actual charges depend on the existing
referee and network plans.

## After a move

The guard closes the gateway, workers and sockets before the main permit ends.
It independently checks the boot clock and kills remaining service processes.
The normal Successor fence also closes the connector. If the referee is down,
the group can be unavailable until it returns. The same URL and Access login
depend on matching deployment settings. Only sessions present in the snapshot
can survive. Running agents, unsaved work, project files and changes after the
copy do not move.

Each member can read `box successor` or `box successor --json`. Dream can use
`dream.notice`, `age_s` and `projects[]`. Each project includes its ID, thread
IDs, folder and a three-way `local_only` result based on local Git status and
known origin refs. Null means unknown. Remote refs may be stale. A missing
folder has `missing=true`. When `clone=true`, offer
`box successor clone PROJECT_ID` only on explicit request. This restores
published content to an absent folder inside that member's home. It never
starts a thread. The separate Dream client must render these fields and
suppress automatic resume for a missing folder.

The former main comes back as a standby. Members should check `preserved`
and `possibly_newer` for work left there. File times are conservative warnings.
Wait for verified copies from the current main, then re-arm the returned
standby with `box successor on` there. This permits the next takeover in the
opposite direction. It does not force an immediate switch. Before installation
the old home is renamed to `~/.dream-return-EPOCH`. A name collision blocks
that member. Nothing is merged automatically.

The `successor-dream` NixOS check runs two member accounts, real SSH, real
systemd sockets and a local signed referee across three guests. It simulates
the gateway, sign-in and Dream workers. Test the actual client and identity
bindings separately before activation.
