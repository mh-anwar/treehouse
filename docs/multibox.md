# Multi-box treehouse

Two or more boxes on one tailnet; the examples call them birchbox (the primary) and oakbox. `BOXES=` in
sharedbox.conf lists them, each box's sharedbox-web answers
`GET /api/box` to the other, and the owner dashboard shows a Boxes card. The gate has a `backend_for(user)`
hook for putting a user's T3 on another box. This note covers what to build on top of that.

## Efficiency or leave it to T3?

Both, split by what each one can see.

**Where an agent's time goes.** A coding agent's own process is light: about 100 MB each on this box right now,
and mostly idle while it waits on the model API. What uses the box is the commands it runs: test suites, builds,
Playwright, type checks, benchmarks. Those are also what the agent sits and waits on. So:

- Moving a whole agent (a T3 thread) to another box saves almost nothing: it was barely using this one.
- Moving its heavy commands saves real time when this box is busy, and **splitting one command into
  shards across boxes** cuts the wait for every agent, even when the box is calm. Nobody does this for agents
  yet. CI systems shard tests, but not from inside an agent's edit-test loop, on boxes friends already share.

**What T3 can do.** Linked environments (`t3 environment link`, `linkedEnvironmentsEnabled: true` here) let one
T3 drive threads on another T3 server, and it shows them in one UI. That covers placement at the level of
threads, done by hand: a person or agent chooses "run this thread over there". T3 doesn't know box load, the
box's limits, the heavy-job queue or which friend owns which account. It can't split a command, and it doesn't
sync a working tree. It just runs a whole agent on the other side, where the code has to already be.

**Answer.** Leave threads, UI and "which machine is this agent on" to T3. Its linked environments are
good, and copying them would be wasted work. treehouse adds what only it knows: **load-aware, command-level
offload with an incremental sync**, plus a load signal that T3 or an agent can read (`box boxes --json`).
That's the efficiency win, and it's what's built.

A caveat about mixed hardware: if one machine is much slower per core (say 0.45x), a single job sent
there finishes *slower* than here unless this box is contended, so `pick()` only leaves this box when another
one has clearly more room (1.5x, with at least 1 core-equivalent more). Sharding is where a slower box still
pays off: it adds its share of capacity. With matched boxes, sharded suites finish in roughly half the time.
Tell treehouse about a slower box with `BOX_SPEED="oakbox=0.45"` in sharedbox.conf.

## What's built (lib/sbmulti.py, hooked into `box`)

`box boxes [--json]`: one line per box: cpus, load, level, mem, disk, "room" (free cores x speed, cut when
the machine is busy, mem >= 90% or disk space is low), and whether *you* can SSH there. Load comes from the existing
`/api/box`, so it's one small HTTP call per box, in parallel, with a 3 s timeout. The JSON includes `best`.

Room (`sbmulti.score(numbers, speed, pending)`) is an expectation, not only the current load:
- Cores taken = the higher of the load (load1, held up by load5 between two test runs) and 0.5 per agent session on
  the machine (every account). A machine with ten sessions waiting for the model has a load near 0 and isn't empty.
- `pending` = cores of work the caller already sent there that the numbers don't show yet, so several starts in a
  row spread out instead of all choosing the machine that was emptiest a moment ago.
- A machine someone is using (`person` in `/api/box`: T3 open there, or typing in an SSH terminal in the last 10
  minutes) keeps 2 cores or 15% back, whichever is more. Linked T3s' own connections don't count.
- Free memory above the machine's reserve (10%, at least 2 GB) caps the cores at 1.5 GB each.
- A receiver needs 15% and at least 4 GiB free on the disk holding the projects. If programs spent at least half
  of the last minute waiting on I/O, the machine counts for half its remaining room.
- Equal scores go by machine name, with the local machine first for tied shard remainders. No suitable peer means
  the work stays here. A machine named explicitly still takes precedence.

**Network readings.** Each machine reads the lowest-metric live IPv4 default route, ignoring disconnected
interfaces. When several routes tie, a possible Wi-Fi path counts as Wi-Fi. The optional `link` in `/api/box`
contains only the sample time, kind (wired, Wi-Fi or unknown), and available signal strength in dBm or negotiated
cable speed in Mb/s. The caller times the same status request (`reply_ms`), which includes server delay.
`box boxes --json` shows these readings and why a machine was skipped. No additional probe runs during selection.

A weak Wi-Fi signal (−75 dBm or below), cable speed below 100 Mb/s or a reply taking 250 ms or more rules out
automatic placement. A sample more than 90 seconds old or over 30 seconds in the future also rules it out.
A reply taking 100–249 ms or healthy Wi-Fi halves the room for ordinary sessions. Neither reduces local room.
Large automatic transfers avoid Wi-Fi at either end. These include command mirrors and shards, background
project copies and database rehearsals. For a task that will transfer a lot of data itself, use the optional
`transfer: large` line below or `box balance --explain --transfer large`.

A single machine works offline. A new member reports its own route as soon as it joins. During an upgrade,
older members still send the Wi-Fi flag, and the caller still times their replies. A machine with no identifiable
physical interface reports unknown. Missing measurements on older versions do not require configuration.

`box run [--anywhere | --on NAME] [--shards N] [--prep CMD] [--back PATH]... [--git] -- CMD...`
- Picks the box with the most room and stays here unless another box clearly wins.
- Sync: rsync into a persistent mirror at `~/.sharedbox/mirror/<name>-<hash>` on the other box. In a git repo
  the project's `.gitignore` files are the filter (`:- .gitignore`, nested ones count). That means only source
  changes travel, deletions propagate, and the other box's own `node_modules`/`.venv`/build outputs are
  excluded, so they're never deleted or re-sent. `.git` is skipped unless you pass `--git`. Non-git folders
  skip the usual dependency and build directories. It uses `-z` for Wi-Fi. Only the first sync is a full copy.
- `--prep "npm ci"` runs on the other box only when the lockfiles (package-lock, pnpm, yarn, uv, poetry,
  requirements, Cargo, go.sum...) or the prep command change. The stamp is kept next to the mirror.
- The command runs as the same user, through that box's `box heavy` (so it queues behind its own heavy work),
  with output streamed back and the exit code returned. It runs under `setsid`, and a watcher kills its process
  group when our SSH stdin closes, so a Ctrl-C or dropped link doesn't leave tests running over there.
- `--shards N` splits the run in proportion to each box's room (this box included). Each shard gets
  `BOX_SHARD`/`BOX_SHARDS` (for example `pytest -p xdist`-style splitting, or
  `playwright test --shard=$((BOX_SHARD+1))/$BOX_SHARDS`). Lines come back prefixed `[box#i]`. The exit code is
  the first failing shard's.
- `--back coverage/ --back test-results/` copies results back afterwards.
- **Failure handling**: no BOXES, the other box down, no SSH login, or a failed sync all mean it runs here
  through `box heavy`, with one stderr line saying why. If a sync fails while sharding, that box's shards
  run here. `SHAREDBOX_REMOTE=1` is set on the far side, so a nested `box run` never bounces back.
  Exit 97 or 98 from the far side means the folder or `--prep` failed there.

### Checks that move by themselves

`lib/sbroute.py` moves type checks, lints and test runs to a machine with more room without anyone asking. The setting
is `ROUTE_CHECKS` (`pure test` by default, `off` for none); `box route` shows what moves and why the rest stays, and `box route off` turns it
off for one account.

- **Where commands are seen**: a folder of small shims (`/usr/lib/sharedbox/route-bin`: npm, npx, pnpm, bun, cargo, go,
  python3, uv) first on agents' PATH. Claude Code gets it from its session-start hook (`CLAUDE_ENV_FILE`), the other
  agents from their launcher; `heavy` asks the same router. A command that can't be a check becomes the real program at
  once. People's own terminals are never touched.
- **What can move**: `kind_of`. A `package.json` script counts only when every command in it is a known check. Fixers,
  snapshot updates, watch modes, builds, paths outside the project, and commands whose project names an environment
  variable that doesn't travel stay here.
- **Learn, then move**. The first run stays here. The background comparison first checks that 12 MB can cross
  the connection in one second. If no peer passes, the comparison stops before copying the project.
  Otherwise the same files run twice on another machine, and
  exit code, test counts and output are compared. Only a clean, faster result (copying included) lets that command move
  to that machine, for 7 days.
  It goes there whenever that machine has 3 cores free, even when this one is idle too. A command that was only ever
  timed here while this machine was busy or its check queue full goes only when there is clearly more room there.
- **The far side** (the `serve` part of lib/sharedbox-route, over the account's own SSH): the project at the same path, the same account
  and machine name, the system read-only, a private home, `/tmp`, process list and network (bubblewrap and pasta). It
  can't reach that machine's databases or servers. It takes a slot in that machine's check queue. No new port or service.
- **Copying**: rsync into `~/.sharedbox/mirror/`, dependencies exactly as they are here, file times to the nanosecond (a copy last used for another
  worktree is compared by content and loses its caches); never `.env*`, keys, tokens or
  credential files, and only listed environment variables.
- **What a comparison covers**: this command in every worktree of the project, as long as nothing is here that wasn't
  there in a clean comparison: dependencies (lockfile and what is installed), scripts and tool settings, `.env` files,
  other files Git ignores (by name, and by content where a check could read them), and for tests the servers named here.
  Something new is compared once more and then known too. More than 4 MB of output isn't compared.
- **Edits meanwhile** don't matter: the files the command saw are set aside right after it ends.
- **When something goes wrong**: the far side writes the exit code down itself. Without it (machine gone, link cut, copy
  failed, stopped for memory) the command runs here. A command that fails there, or skips tests it
  wasn't known to skip, runs here before its result is shown, until failures have matched twice. A failure that says
  something is missing always does, unless the same thing is known to be missing here.
- **Files back**: only those the command changed; one that changed here meanwhile is kept and the other written next to
  it as `FILE.treehouse-remote`.

What stays: builds, job containers, commands that aren't in a Git project, and tools started by path
(`node_modules/.bin/vitest`, `.venv/bin/python`). Tests: `tests/test_route.py`.

### Browsers that move

`lib/sbbrowser.py`: the headless browser of a Playwright (or Puppeteer `pipe: true`) test runs on a machine with room;
the test runner, the app and the database stay. Off by default: add `browser` to `ROUTE_CHECKS`. Projects change nothing.

- **How it gets in**: for a command that names a browser test, `sharedbox-route-shim` loads a small Node hook
  (`NODE_OPTIONS`). It hands a headless Chromium started with `--remote-debugging-pipe` to `sharedbox-browser`; Python's
  Playwright starts its browser from Node too. A test started some other way (`node my-test.mjs`) runs here.
- **One ssh connection carries everything**: the debugging pipe, the browser's network, files. No debugging port and no other
  port is open on any machine, so no other account can reach the browser or the app through it.
- **The network is the agent's machine's**: the browser has a network namespace whose only card is a wire (Ethernet frames
  over ssh) to `passt` on the agent's machine, which makes the connections there, as the agent's account. The browser
  itself connects to the real addresses, so Chromium's own rules (a public page may not ask a local server), its errors,
  WebRTC, `navigator.onLine` and a proxy the test sets work as here. Names are looked up on the agent's machine, its hosts
  file included. Every TCP port that listens on the agent's loopback listens on the browser's too, as soon as it does there,
  so `localhost:3000` is the agent's app and two agents can use the same port. A SOCKS proxy (the first version) was
  simpler, but Chromium skips the public-to-local check for anything behind a proxy: a test passed that should fail.
- **The other side** (bubblewrap, as for checks): system read-only, empty home and `/tmp`, no processes of anyone, no
  privileges, no way to that machine's network or its other sockets.
- **That machine's own work comes first**: all browsers are in `browsers.slice` (weight 20 against 100 for everything else
  together, at most 60% of the memory), each in its own group with 2 GB. Only root can put a process there, so a small
  socket-started service does (`nix/parts/browsers.nix`, `/usr/lib/sharedbox/sharedbox-browser place`): no input, one answer. It counts places
  for all accounts together: `BROWSER_SLOTS` (`auto`: half the cores), at most what 60% of the memory holds at 2 GB each, and
  none while less than a quarter of the cores or memory would be left; ones that just started count at what they will
  use. A browser it turns down asks the next machine, then starts here. When memory runs out they go first.
- **Other accounts there** see that a browser runs and its options (`ps`), nothing else: its files and `/tmp` are in its
  own mounts, its connections in its own network, a proxy's password isn't on a command line, crash dumps are off, and the
  copies of browsers are in a folder only its account can open. Any account can take places; all that does is keep
  browsers away.
- **What comes back isn't trusted**: a download is saved only as a plain file name in a folder the test runner itself named.
- **The same browser**: the exact Playwright build and the account's own fonts are copied once, in the background on a
  connection of their own; until then browsers start here. Not used: a machine with other system fonts, or whose link
  takes over 5 ms (Wi-Fi). A check that fails for a reason that can pass is repeated after 10 minutes, any other after a day.
- **Where**: the roomiest ready machine with at least 3 free cores and more room than this one.
- **Files**: uploads go along under another path (the page sees only the name), so any folder works; the fake camera's and
  microphone's files too. Downloads come back before the test hears of them; screenshots, videos and traces already travel
  over the pipe. Over 256 MB up, or 2 GB with everything else down: stays here.
- **What stays here**: windows, saved profiles, extensions, options that name a file, `--remote-debugging-port` (agent-browser,
  agentsurf), Firefox, WebKit. A `file://` page or an extension that a test asks for only later gets a clear error, and
  that project's browsers stay here for a week.
- **When something goes wrong**: before the browser there has answered, it simply starts here and nobody notices. After
  that, a lost machine is a browser crash: that test fails, its output says why, and browsers start here for 10 minutes. A
  test runner that is busy or paused is no lost machine: up to 256 MB are kept for it. A page that needs more than the
  2 GB crashes, the output says so, and that project's browsers stay here for a week.
- **Differences a test could see** (`nix/tests/browser-features.spec.js` compares 100 things): the other machine's
  `navigator.hardwareConcurrency`, `navigator.deviceMemory` and storage quota. Not carried: UDP to `localhost` (HTTP/3 or
  WebTransport to a local server), certificates installed only in the account's own browser store, sound and video
  devices, programs for other link types. A local connection is accepted before the server here has: one that refuses right
  then shows as reset.
- **Off**: `box route browsers off` for one account, within one browser start; running ones finish. Copies nobody uses go
  with the weekly clean.

`TREEHOUSE_ROUTE=local CMD` keeps one here, `TREEHOUSE_ROUTE=why CMD` says why one stayed, `box route browsers` shows
the machines and why one isn't used. Tests: `tests/test_browser.py`, `vm-browsers`, `vm-browser-features`.

SSH destination order: `~/.sharedbox/boxes.json` `{"name": "user@host"}`, then a `~/.ssh/config` Host whose
HostName is the box's IP (e.g. a hand-written `Host oakbox` alias for a differently named account there), then `<same user>@<tailscale ip>`.

Tests: `tests/test_multi.py` covers scoring, the pick margin, the shard plan, identity, rsync argv, the prep
key, and the remote script, run with local `sh`, including its exit code and kill-on-stdin-close.

## What each box needs

1. `BOXES` naming every box: `box machines add NAME` does it everywhere (docs/joining.md); by hand
   `box friends boxes "NAME=IP NAME=IP"` on each. Optional: `BOX_SPEED=oakbox=0.45` on every box.
2. Owner: works with an `ssh oakbox` alias in ~/.ssh/config. Friends: federation ("Accounts across boxes") gives them
   the account and keys on the other box. Until then `box run` runs here for them.

## Accounts across boxes

**Decision: one source of truth (the primary) publishes a signed roster; every other box mirrors it with the
same UID; per-user box-to-box SSH keys; T3 linked server-to-server; AI sign-ins shared within groups of
machines the user chooses (all linked machines by default), see "Credentials" below.**
Built in `lib/sbfed.py`, `sharedbox-admin fed-*`, `box _fed-user`, `box boxes setup|login`.

### Options compared

| Option | Verdict |
|---|---|
| (a) Mirror accounts (same name/UID/groups/limits) pushed by root over root SSH | Works, but needs root-to-root SSH trust (a root shell on the other box if a key leaks) and touches sshd/root's authorized_keys. |
| (b) Shared/network home (NFS or sshfs over Tailscale/Wi-Fi) | No. Over Wi-Fi or a slow link every `git status`, `node_modules` read and SQLite lock goes over the air; one box down freezes the other's agents; file locking and inotify (dev servers, T3) misbehave. The opposite of "capable". |
| (c) On-demand (create on B the first time it's needed) | Slow first use (the T3 download, an empty home) right when the user wants it; still needs an identity source, so it's (d) with a worse trigger. |
| **(d) Single identity source: the primary publishes a signed roster, secondaries pull** | **Chosen.** Pull over the existing tailnet web port, no root SSH, no new daemon (a 5-minute timer). The signature makes it safe even though anyone on a peer box can open a socket from that box's IP. Each box keeps its own home on its own disk: full local speed. |

Mirroring (a)'s *result* (same UID, groups, limits, port block) with (d)'s *transport* gets the best of both.

### How it works

- `BOX_ROLE=primary|secondary` in sharedbox.conf (default primary). Invites and `useradd` happen only on the
  primary; a secondary refuses `box invite`/signups with a pointer to the primary.
- Every box has a root-only signing key `/etc/sharedbox/fed/box_ed25519` (`sharedbox-admin fed-init`, run by
  install.sh) and an `allowed_signers` file of the boxes it trusts (`fed-key` on one box prints a line,
  `fed-trust '<line>'` on the other; since "Key exchange is automatic" below, only needed after a key changed).
- `sharedbox-fed.timer` (every 5 min, oneshot `sharedbox-admin fed-sync`) on every box:
  1. Builds this box's roster: each friend's name, uid, status, limits, home box, their per-user box-to-box
     public key (`~/.ssh/id_treehouse`, made as the user on first use) and, on the home box only, the keys
     the user added themselves (their laptop). Plus this box's SSH host key, and fingerprints of the owner account's keys
     here (`~/.ssh/id_*.pub`): the others' security check knows them, they authorize nothing. Signed with `ssh-keygen -Y sign`
     (namespace `treehouse-roster`), written to `/var/lib/sharedbox/fed/roster.json`, served by sharedbox-web
     at `GET /api/peer/roster` to BOXES IPs only (same check as `/api/box`).
  2. Pulls the other boxes' rosters, verifies the signature *for that box's name*, refuses older serials
     (replays) and future timestamps. The last good roster per box is kept in root's state file.
  3. Secondary only, from a fresh primary roster (< 2 days old, so a long outage never suspends anyone):
     creates missing accounts with the **same uid = gid**, groups, shell, 0700 home, limits drop-ins and port
     block (port_range is derived from the uid, so ports match too); resumes and suspends to match; copies
     per-user `limits`. **Never deletes**: removed on the primary = suspended here, home kept (like the
     primary's own suspend). Conflicts (name or uid taken by a non-treehouse account, uid outside the friends'
     range, an account here that isn't a copy) are logged once and left alone.
  4. Every box, as each user: a managed block in `~/.ssh/authorized_keys` with that user's keys from the
     other boxes (same uid only, no key options allowed), `Host <box>` blocks in `~/.ssh/config`
     (`User <same name>`, `IdentityFile ~/.ssh/id_treehouse`) and pinned host keys from the signed rosters in
     `~/.ssh/treehouse_known_hosts` (no TOFU prompt). So `ssh oakbox` works as `dave` from birchbox and
     back, and `box run --anywhere` works for friends unchanged (sbmulti's `ssh_dest` already prefers a Host
     whose HostName is the box's IP). Written only when the content changes.
  5. Every box, as each user, every 12 h or when keys changed (`box _fed-user link`; `box boxes setup` runs it
     on demand): links the other box's T3 into this T3 (`t3 environment link http://<ip>:<their port>
     --pairing-code <token from box _portal t3-pair there> --access full-access`), renewing a week before T3's
     30-day expiry. Both boxes do this, so the link goes both ways. From the home box only: copies the GitHub
     token (`gh auth token | ssh B gh auth login --with-token`) and the git identity if B has none.
     The owner account isn't in the registry and gets the T3 links only, no keys or sign-ins. A link T3 says must be
     linked again (refused there, credential lost) is made anew whatever its expiry says.
- Friends reach B **through their usual T3**: a linked environment is server-to-server (A's T3 talks to B's T3
  over the tailnet), so it works from the public Cloudflare site with no Tailscale on the friend's laptop.
  The gate's `backend_for()` stays as it is (each friend's main T3 remains on the primary).

### Credentials: what is copied between machines, and how

- **GitHub** (`gh`): an OAuth token that doesn't rotate and is meant to be used from many machines. Copied.
- **AI subscriptions** (Claude, ChatGPT/Codex, Google/Antigravity) are shared within *groups*: the machines in one
  group for a provider use one sign-in, copied between them by the tick (about every 10 minutes; the newest
  wins). Each person's linked machines start in one shared group for all three providers. Existing private
  choices and named groups survive upgrades. If an older machine has a different ChatGPT or Google account,
  sign out there and select the shared account to replace it. `box login KEY --machines`
  shows the groups, `box login KEY --share-with all|none|MACHINE` moves a machine (`none`: a sign-in of its own).
- Where it goes: a sign-in is copied or started only on the machine whose key is in its signed roster, at its address in BOXES, in this
  person's own account there. A name in ~/.ssh/config that points elsewhere changes nothing. Root writes what is checked
  (`fed/known_hosts`, `fed/owner-accounts.json`); while a machine hasn't confirmed who it is, nothing is sent.
- What is copied, and why it holds up: for Claude, the one-year token from `claude setup-token`, which doesn't
  rotate (not `~/.claude/.credentials.json`, whose rotating refresh token would break the other copies at the
  first refresh). For Codex, `~/.codex/auth.json`: its refresh token does rotate, see the next point. For
  Antigravity, its token file. Each copy is the person's own file, in their own home, moved over their own SSH.
- One ChatGPT sign-in on several machines. What Codex does (read in its source and tried against a made-up server, version
  0.180.0): it renews in the last 5 minutes before its access token ends, or when ChatGPT answers 401. Just before, it
  reads `auth.json` again and uses a newer one of the same account instead. The refresh token works once; a second machine
  that sends it is told "already used", saves nothing, and takes a newer file at its next request without a restart. All
  copies end at the same moment, so without help busy machines renew in the same few minutes. What treehouse does, and
  whenever one of these isn't certain it does nothing and Codex renews by itself:
  - Who gets it: only machines of the same group. Up to 3.1 a machine's own group was named after it, and only a machine that
    joined it knows. So when birchbox and ashbox both say that they share with everyone, a third one's answer can still
    change that: it may be in a private group with one of them. One answer is enough for good, also from a machine that is
    off now. While one never answered, two machines go on exchanging a sign-in they already share (one has a copy of what
    the other has or had, or both come from the same sign-in); only a machine without one, or signed in there by itself, waits.
    `box login codex --machines` says for whom, and `box login codex --share-with all --on MACHINE` settles it by choice.
  - A machine with another account keeps it: sign out there to make way for the group's. `--share-with` says so in its answer.
  - A sign-in that a machine brings along into a group gives way to the group's own. When nobody else there has one, it is the
    group's from then on; when several brought theirs, the first name's is.
  - Newer means issued later by ChatGPT, as the token itself says; never by a machine's clock or a file's date. Equal or
    unknown: nothing is replaced. An older treehouse can't say, so it only gets one when it has none, or has one this
    machine had before.
  - Before: a day ahead (or a quarter of its life, when that is shorter) the first machine by name has Codex renew it. Only
    when every linked machine answered, all in the group have this version, and each with this account said that it doesn't
    renew meanwhile. One machine that is off or older switches this off for as long as it is.
  - The renewal is a systemd unit of the account. Nobody's time limit ends it, and Codex is never killed: it may be saving.
  - At once: another unit notices that `auth.json` changed and copies it to the group. The tick still does that too.
  - A group change, a sign-out and a renewal wait for each other, up to the last delivery. Leaving the group first makes
    sure that another machine has this very copy or a later one, then compares the file again with Codex's own lock held and
    removes it before letting go; if none can be reached, it says so and changes nothing. A machine that has none yet
    gets it too, unless it signed out on purpose. A sign-in that never was
    on another machine of the group holds nobody up.
  - With an old copy (a machine that slept): `codex` starts through treehouse's launcher, which compares the time with
    `~/.sharedbox/codex-due`. With less than 10 minutes left the group's newer one gets 2 seconds to arrive (3 at most in
    all). It is never renewed then: Codex does that itself as it starts.
  - Refused: before a sign-in is called signed out, the machine asks its group for a newer one and checks again.
  - Copies are put in place under Codex's own lock (`auth.json.lock`).
  - Signed out with `codex logout`: the launcher notes which sign-in it was, and only one issued later is taken there again. Codex
    also ends the sign-in at ChatGPT then, for every machine (`codex login` does the same to the one before). To sign out
    one machine only: `box login codex --logout`.
  - What stays possible: two machines whose copies run out while they can't reach each other, or that start Codex in the same
    moment then, both renew, and one is refused until the other's arrives. A machine that leaves a group keeps its copy until it signs out; whichever
    of the two renews first ends the other's. After `codex logout` on one machine the
    others' copies are dead, which shows only when one is used; until then a machine that joins still takes it. A Codex
    that crashes between renewing and saving loses the sign-in. Codex doesn't show that it is renewing: signing out in
    those
    seconds loses the renewed one for the group.
- A machine that isn't signed in yet: `box boxes setup` lists what's missing, and `box login claude --on
  oakbox` runs the same device login the dashboard uses over the user's SSH and prints the link (for Claude it
  takes the code back with `--code`). The human clicks a link; the agent does the rest.

### Same rules on both boxes

Limits, janitor, tick, agent rules, `box` CLI: identical code and the same sharedbox.conf (except BOX_ROLE and
public-site settings). Limits are copied per user. Projects are not shared: git is the source of truth; `box
run` mirrors are caches, removed by the weekly clean once unused for MIRROR_KEEP_DAYS (7). With less than
DISK_LOW_FREE_PCT (20) of the disk free, they go after 2 unused days, checked every 6 hours.

### Setting it up

`box machines add oakbox` on birchbox, and its code on the new machine: docs/joining.md. By hand, without a code:

1. On the new box: `treehouse-setup --join birchbox` (docs/nixos.md section 2) sets `BOX_ROLE=secondary` and `BOXES`.
2. On birchbox: add the new box to `BOXES` (`box friends boxes`). The boxes then trust each other's keys on first
   contact ("Key exchange is automatic" below).
3. Within 10 minutes (or `sharedbox-admin fed-sync --force` on each) the accounts are mirrored.
   `sharedbox-admin fed-status` shows what each side did.

### The same settings everywhere

The primary's roster also carries the settings meant to be the same on every machine (`SHARED_SETTINGS` in `lib/sbfed.py`: updates,
restart days, limits per person, who may join, ...), with defaults filled in. Each secondary compares them with its own:

- `SHARE_SETTINGS=on`: takes them over and applies them. A machine set up with `--join` or the USB installer starts this way,
  so it matches the others from its first sync.
- `report` (the default): changes nothing; `sharedbox-admin fed-status` and the health check name what differs.
- `SETTINGS_OWN="TASKS_MAX REBOOT_TIME"`: what this machine keeps for itself.

CPU protections are part of the NixOS configuration and need a restart, so those are only ever reported. Settings fixed in
`services.treehouse.settings` stay as they are there.

### Risks and limits

- Root on any trusted box can add keys to any friend on the others (rosters contribute keys). All boxes belong to
  the same owner; `allowed_signers` is the trust list. How a machine gets into it and out again: docs/joining.md.
- The owner account on a trusted box can name a key in that box's roster, and the others' security check then doesn't
  report it as new. That account can already sign in to them; any other new key is still reported.
- T3's linked-environment polling may wake a friend's socket-activated T3 on the other box now and then; watch
  memory on oakbox after the first day.
- `t3 environment link` is a T3 CLI surface that may change; a failed link is logged (`fed-status`) and
  retried, nothing else depends on it. A link that fails twice in a row (or for a day) becomes an incident
  for the crash-fixing agent (lib/sblinkfix.py, rules in share/crash-review/T3-LINKS.md): one per pair of
  boxes and kind of error, sent once, removed when the links work again. Its state shows on the Machines tab
  and in `box boxes`.
- The owner accounts are not mirrored (they may have different names on each box): the owner keeps
  an `ssh oakbox` alias.
- A friend's files on B are separate: an agent that edits on B must push to git (said in `box help boxes`).

## Projects on all my boxes (lib/sbprojects.py)

T3's automatic load balancing (T3 app: Settings > Environments > Load balancing) only balances a project that
exists on several connected environments. Federation links each person's T3s; this puts the same projects in the
same folder on every box. Per person and per project, opt-in: the Account tab's "Projects on all your boxes" card
or `box projects everywhere NAME on|off` (`box projects --json` lists repos in ~, which can be copied, and the last
result per box). The choice lives on the box where it was made, and that box pushes it: `sharedbox-janitor tick`
runs `box _projects-sync` as the person under nice/ionice; every 30 min (or right after the choice changed) it
SSHes to each other box in BOXES as the same user and runs `box _projects-here`, which blobless-clones a missing
project from its remote, or fetches and fast-forwards a copy that is clean and has no commits of its own. Anything
else at that path is skipped and reported, never overwritten or deleted; off only stops the syncing. Each copy is
registered in that person's T3 there with `t3 project add PATH --title NAME` (once; "already exists" counts).

## Agent balancing (lib/sbplace.py, lib/sbbalance.py)

A new agent session starts on the machine with room, without the agent or a person choosing. What T3 offers, and why
treehouse doesn't use it directly:
- No server-side setting chooses the machine for new threads. T3's own load balancing (Settings > Environments >
  Load balancing) is a client setting kept in the browser or desktop app (off by default, weights per environment),
  so treehouse can't turn it on or tune it. It only balances threads a person starts from the composer, in a project
  that exists on several machines, and scores machines by free CPU and memory alone. Turning it on in the T3 app and
  keeping projects on every machine (below) is still the right move for threads people start.
- Agents start sessions with T3's tools, and a PreToolUse hook sees every call before it runs and may rewrite it.
  That is what treehouse uses.

**What can move, by start method:**

| Start | What the hook does |
|---|---|
| `t3_thread_launch` | Rewrites it: `environmentId`, that machine's `projectId`, the caller's model and mode, a worktree at the same commit. `scratch` threads too. |
| `delegate_task`, isolation `worktree` | Rewrites it: `target.environmentId` + `projectId`. T3 starts a linked delegate's checkout from the origin's branch, not from the parent's commit, so the task text names the commit: the session checks it is there and otherwise switches to it (never a `git reset --hard`, which careful agents refuse). |
| `delegate_task`, isolation `shared` (T3's default) | Moves (as a worktree) only for roles whose result is their answer (`research`, `review`, `test`), from a clean checkout. Everything else edits the caller's checkout and stays. |
| `create_threads` | T3 always uses the caller's project and checkout, so a rewrite can't move it. Refused once with the exact `t3_thread_launch` calls to make; the same call again runs here. |
| Claude's `Agent`, Codex's `spawn_agent` | Can't move: they run inside their parent's process. Only their heavy commands can run elsewhere. |

**Where.** `/api/box` of every machine at once, `sbmulti.score` for each ("Room" above), minus the starts of the last
minutes by this account (each counts as a core for 3 minutes, then fades until 10), then `sbmulti.pick`: leave
only for clearly more room (1.5x and one core). The choice and its count are one step under a lock, so starts at the same
moment see each other and spread. So on a calm 8-core machine with an idle 24-core one, the first
starts go to the big one, later ones spread. A machine past its limits (struggling, below) sends work to any machine
with room and receives none; one on Wi-Fi counts for half its room (checkouts and dependencies have to travel); and neither does one with less than 15% of its disk free. A shared delegate leaves installed dependencies behind, so it only moves once less than
half of this machine's cores are free.

**Asked before staying.** Reasons that lie only in how the caller put it (it says "this machine", names a machine or a file that is
here, isolation `shared` for work that edits files, the id of this machine's own T3) used to keep a start here silently. In
one group of machines that was nearly every start: agents write such sentences by habit, and one machine ran at twice its
cores while four idled. Now, when this machine is struggling or has less than 15% of its cores free and another clearly has
more room, each distinct start is refused once with the numbers and what to change. A reworded call with the same title
gets no second question. Repeating the original call keeps it here and stops the questions for that session for 30 minutes.

A file written as `NAME:/path` can travel. The new session copies the input and returns results only to a named destination.
An explicit way to read a file remotely, such as “From another machine read it with `ssh birchbox cat /data/shop/brief`”,
also lets the task move. This exception covers simple quoted reads. A redirect, another command inside the quotes, a local
service or an instruction to stay here still ties the task to the machine.

**What stays here:** a machine the caller named by id; a task that names a machine, says "this machine", uses a
service on localhost or a file or folder that exists here, however it is spelled (`~`, `$HOME`, `file://`). Paths into the
checkout itself are made relative instead, unless what they name isn't in the commit the new session gets;
attachments; for work in the caller's own checkout also uncommitted changes, a server
running from it, or a named file that Git ignores. A localhost service (a database) in the project's `.env` files keeps all
work here, in a new worktree too, except a `review` or `research` delegate, which only reads: elsewhere there is neither the
file nor the service, and treehouse never copies either. A new worktree never gets uncommitted changes, here or there,
so they don't hold it. Commits that aren't pushed don't either: the new session fetches the exact commit from this
checkout over SSH (nothing is pushed anywhere; a ref under `refs/treehouse/` keeps it fetchable for a day after its branch has moved on), on machines that said they can reach this one. Only machines in BOXES can receive work: a linked laptop never does.

**The project there.** `box _route-info` over SSH gives each machine's T3 projects by repository and which agent
logins it has; cached in `~/.sharedbox/route-peers.json`, used for up to a day, read again in the background after
10 minutes. When the best machine lacks the project, this start goes to the next best (or stays) and the project is
cloned and added to T3 there in the background (the same code as `box projects`: a folder that is something else is
left alone), so the next start can go. A machine that couldn't take it leaves the turn to the next one for 6 hours, and `box balance`
says why it couldn't. A copy cloned from the folder on this machine counts as the same project; the new session then always
fetches its commit from here, because "origin" means something else there. A provider that isn't signed in there rules the machine out.

**Never in the way.** A start here costs about 0.2-0.3 s, one that moves about the same with a warm cache. The whole
hook has 5.5 seconds, and ends within 7 whatever hangs (an overloaded machine is slow to answer, which is when moving matters most); a machine that doesn't answer in 1.5 s is skipped for a minute. Any error, timeout or missing piece
runs the call unchanged; what it was waiting for is then read in the background for the next start. T3's links, which take
seconds to read, are used for up to a day and read again in the background. If a moved start fails, the same call again
runs here, and that machine gets no new ones for 10 minutes. Claude Code's transcript says whether the first call failed, so
several starts with the same task are not taken for retries; Codex's doesn't, so there the second one runs here. The hook never answers a permission question: Claude Code takes a rewritten call without that, and Codex, which
doesn't, is only balanced where nobody is asked: approvals off, or a T3 thread with full access.

**Seeing and stopping it.** `box balance` shows each machine's room and the latest starts with the reason and how long
the decision took (`~/.sharedbox/placements.jsonl`), and the last 7 days in numbers: starts, moved, kept here although another
machine had more room, and the commonest reasons for that. `box balance off|on` is per account, `BALANCE=0` per machine.

**What a task needs** (lib/sbcapable.py). T3's tools have no field for it, so an agent writes it into the task (or the message
of a launch). A task without the block is placed as described above.

    ```treehouse-needs
    project: github.com/ada/shop
    commit: 0123456789abcdef0123456789abcdef01234567
    tools: node >=22 <25, ffmpeg
    isolation: worktree
    transfer: large
    provider: codex
    model: some-model
    ```

Every line is optional. The project is the repository's address and the commit is complete, because a folder name or a branch
proves nothing. The call still decides what starts: where it contradicts the block (another project, model or provider, no
checkout of its own) it is refused once with what to correct.

*Filtered first, scored after.* Each machine answers `box _route-check` over SSH, and says only what was asked: whether its T3 has this
one project, whether it has the commit, the named programs and their versions, and for the sign-ins that could do the work numbers, yes and
no. No paths, labels or names of anything else. What comes back is rebuilt from the parts that have the right form (`clean_answer`), and the
rest counts as not said. Each check is yes, no or unknown:

| Check | Yes | No | Unknown |
|---|---|---|---|
| Project | its T3 has that repository | a copy couldn't be made | it can get a copy; made in the background for a later start |
| Commit | it is there, on the project's origin, or fetchable from this machine | nowhere to fetch it from | this machine doesn't know the commit either |
| Tool | installed, in that version | missing or another version | the version can't be read |
| Program, sign-in | installed; saved | not installed; not saved | it didn't say |
| Choice | | the plan is set to get no new work (`never`), unless the call names it | |
| Provider | T3 confirmed the sign-in and lists the model, within 6 hours | not accepted, or the model was refused in the last 10 minutes | no recent check, or the model isn't listed |
| Allowance | | used up (lib/sbpause.py), or it would use a paid key | |

One "no" refuses a machine, one "unknown" leaves it out for now, and only the rest are scored. This machine is judged as well: when it
lacks something, the task goes to one that doesn't, however much room there is here. It may still take a task when something is
only unknown. No model is called to find any of this out. When no machine qualifies, the call is refused once with
each machine's reasons; the same call again starts here.

*One allowance counts once.* Two sign-ins on different machines are one allowance when their ids agree (a hash, `sbpause.allowance`), and two
when they differ. Where one has no id it is a guess: the same reset times, else the same name. Sign-ins are always compared two by two, so an
unnamed one that may be the same as two known ones doesn't join those. Each sees the agents, starts, refusals and pauses of all that may be
its own. A pause ends early only when the same allowance worked after it, and is remembered until
the machine that reported it says otherwise in a later answer. A nearly used up plan is taken only when no other is left. With the
router on, another sign-in of the same company may take the task, never one other than the call or the block names (`provider:` with a sign-in's own name).

*Account checks with Auto.* Before moving a session, the subscription router checks the sign-in on both
machines over the existing private connection. Both must report the same provider, sign-in and nonempty account
fingerprint for a subscription. This also applies to substitute plans. A matching billing type, proxy address
or reset time alone cannot establish identity. Missing evidence keeps that sign-in off the remote machine.
The start names the verified sign-in explicitly. No credentials are sent.

*At the start.* Auto gets fresh account evidence for each move. Other answers are kept for 10 minutes. One that refused is asked again at the next start, and the chosen machine right before its
start, this one too, unless it answered within 15 seconds. When it refuses then, or doesn't answer, one other is tried, then none. A
machine without room, or one that refused this very start, gets nothing.

*Never twice* (lib/sbstarts.py). A call with a block or a `clientRequestId` is reserved in a ledger (`~/.sharedbox/route-starts.json`), and there is
one way to that: `reserve` in lib/sbplace.py, under the ledger's lock, as the last thing before the hook answers, wherever the start goes:
moved, kept here, sent to a machine the caller chose, or insisted on. Without the reservation a call with a block is refused, also when time runs
out, something fails, or the ledger can't be read or written. The new session's text carries the start's id. The same work is the same session with the same
request id, or with the same text when one of the two calls had a block; another title, model, machine or start method doesn't make it other work.
It is held until it is known what became of the first:
- T3 said in the transcript that it started: the same request id is held, one more without it is a wish.
- T3 refused it in its own form, with a code it only uses before it starts anything: one other machine is tried.
- Anything else, a cut-off transcript or none (Codex) included: the first machine is asked for a thread with that id. There is one: the
  call is refused and names it. It can't be told, or the start is less than two minutes old: refused until it is known.

A call with a request id and no block that only ever went to this machine's T3 is T3's own matter: T3 answers a repeated id with the first result.
Its text gets no id, its repeats go there as they came and are never refused, and no other machine is asked. A repeat that names another machine is
tracked like any other start, because that T3 doesn't know the id. When the ledger can't be used in time,
it starts here too, unless the ledger, the state file or the log says that this id was moved.

Every refusal says how to go on. A higher `attempt: 2` in the block is a new wish; attempts of one piece of work only go up, and a call without a
block belongs to the last one. A call with neither block nor request id is never held, unless it repeats the text of one that had a block: that is
also the way on when the ledger can't be read. A start counts for a day, and a damaged ledger is left as it is for a day.
Limits: T3 offers no way to withdraw a request, so one that arrives more than two minutes after it was sent, once another start was allowed, would
still run. A thread launched without a first message can't say what it needs. `create_threads` ignores the block; the launches it is turned into
don't.

*Seeing it.* `box balance --explain` (with `--json`) says which machines can run a task, which can't and which aren't known, with
reasons and nothing about who else works there: `--needs FILE` reads a task, or `--project`, `--commit`, `--tool "node >=22"`,
`--provider`, `--model`. `--shell` is for a command: it needs no sign-in and no T3 there, and `box run --on NAME` runs it. `box balance --dry-run on`
leaves every start where it goes today, the block read as plain text, and logs beside it where its needs would have sent it; for a task without the block those are
its project, commit and model. The second opinion is worked out after the hook has answered. `box balance` counts for the last 7 days how
long choosing took, starts refused before they began, and those that then started elsewhere. The comparison's log line holds
machines, reasons and names of tools: no title, task text, project or commit.

**Used-up plans** (lib/sbpause.py). For every start, a machine whose sign-in is known to be used up for that model isn't chosen, and the
answer to the caller says when T3 may hold the new session, or when an earlier delegate restarts by itself.

**Struggling** (`box pick`, lib/sbbalance.py) = any of disk stalls (all active work waiting for I/O for at least
25% of the last minute, PSI full avg60), memory pressure (PSI some avg60) >= BALANCE_MEM_PSI (10%), load5
per core >= BALANCE_LOAD_PER_CORE (1.5; load1 jumps with every test run), free memory < BALANCE_MIN_FREE_GB (auto: 10% of
RAM, at least 2 GB), agent processes (claude/codex/opencode, every account) >= BALANCE_MAX_AGENTS (auto: 3 per core).
Hysteresis: struggling from the first sample over any threshold; recovered only after every signal stays under
BALANCE_CALM (0.7) of its threshold for BALANCE_CALM_MIN (10) minutes. State per account in `~/.sharedbox/balance.json`,
sampled whenever asked; a state older than the calm window, from another boot (`boot_id`) or from the future (clock went
back) is dropped and the current sample is judged alone. By default, once a disk stall trips the local limit, full
waits must stay below 17.5% for ten minutes of regular sampling. A busy background job alone cannot trip this limit.
Older peers without full I/O readings keep their other checks. Peer selection uses current readings and each peer’s size.

**Install.** `/usr/local/bin/box _balance-hook` in each account's `~/.claude/settings.json` (skel and `sync_hooks` add it
once through lib/sbhooks.py; `python3 -I /usr/lib/sharedbox/sbhooks.py remove`, run as that account, takes it out again). Its matcher gains new tools by itself unless the user
changed it. Codex gets the same hook from `/etc/codex/requirements.toml` (etc/codex-requirements.toml, NixOS module):
a hook in a person's own Codex settings only runs after they trusted it by hand, a machine-wide one runs at once.

Not covered: whether T3 itself is slow is not measured. A session that's already running is never moved
(`t3_thread_handoff` exists, but moving a live session and its dev servers is the agent's call). Work only another
machine's agents just placed is seen once their sessions run.

## Agents with their database, app and browser (lib/sbworkspace.py, off by default)

Balancing keeps work that needs a localhost service on this machine. `WORKSPACES=1` (on every machine that takes part)
lifts that for a project that says how its services start (`.treehouse/workspace.toml`; `box help workspaces` lists the
keys), and only toward a machine that has proved it can run them.

**Rehearse, then move.** `box _workspace-prepare` runs in the background whenever such work starts here (at most
hourly). It picks the machine with the most free memory that isn't ready. That machine makes a copy of the project with this
machine's own base branch, brings the carried Docker volumes, installs what is missing, and does one complete start in a
throwaway checkout: packages, services, the project's `check` (a browser test), stop, remove. Only then is it ready. It
refuses when it's busy (load above half its cores), short of memory or under 20 GB of free disk, while another rehearsal
runs, when a path in `absent` exists (production's key), or when other accounts could read Docker's data. A start never
waits for a rehearsal: it runs here and a later one can move.

*Ready ends* when the project's file or lib/sbworkspace.py changes, after 7 days, and when a start there fails. Changed
lockfiles, migrations or project scripts don't end it (every start installs packages and applies migrations itself), but
it is rehearsed again after a day.

**A moved start.** The hook decides as before, with two more conditions: ready, and free memory above the machine's reserve
for `memory_gb` plus the same for every start on its way. This machine counts as full by the same sum. In parallel with T3's
start, `box _workspace-go` tells the other machine; it fast-forwards the base branch, waits for the checkout T3 makes
(`.git/worktrees`), gives it a free `$SLOT` and runs `setup` and `up` side by side. The agent works meanwhile, and
`eval "$(box workspace env)"` waits for the services. A newer carried volume is waited for at most 15 s; after that it's
for the next start. Without `$SLOT` in `up`, two agents of the project couldn't be kept apart, so only one goes there at a time.

**The way back.** A timer saves every workspace each minute: a commit made with its own index (the agent's index, files
and branch don't change) with everything Git doesn't ignore, pushed over SSH to `refs/treehouse/away/MACHINE/ID` in this
machine's repository; its branch goes to `refs/heads` too when that is new or a fast-forward. While this machine is off,
the next one in BOXES keeps it in a bare repository. Never to the project's origin: uncommitted files can hold keys. What Git
ignores is listed in the commit and in `box workspace`. A ref someone changed here is kept and the work saved under
a second name. Services are removed when the checkout is gone, and put to sleep after 12 quiet hours.

**Numbers that must be unique** (migrations): `box workspace claim KEY N` pushes a commit to
`refs/treehouse/claims/KEY/N` in the origin with "only if it doesn't exist", which the origin decides, so no machine of
ours has to be on. It holds the number, the branch name and the time. Unreachable origin: no number. Claims never expire by
themselves, because the branch may be on a machine that's off. A project without this keeps its numbers home: `locked` makes its
own counter read-only on other machines.

**What is guessed.** `stay` words keep a task here (production, merging). They miss some, so a moved agent is also told that
such work only happens here and that there are no keys to look for, and the rehearsal checks that there are none.

Considered and not used: one database shared over the network (every query waits for Wi-Fi, one machine off stops all);
shared homes; dev containers (slow builds, Docker inside Docker, agents run outside them); one machine that hands out
numbers (off means nobody gets one); a range of numbers per machine (migrations run in order, so late low numbers break a
release); spare databases kept running (about 330 MB each, for the 27 s a start takes beside the agent's first reading).

**Threads that already run** stay a person's choice. T3's handoff (0.1.17) carries the messages, commits and uncommitted
files into a new thread, but no tool results, ignored files or database, needs a click, and refuses while subagents work.

Not covered: Supabase or Compose projects without a file (their work stays here as before); `create_threads`; starts for
which the caller chose the machine. Tests: `tests/test_workspace.py`, and the placement part in `tests/test_place.py`.

## Turning machines on and off (lib/sbpower.py)

The owner turns any machine on or off from another one: `box power` (list), `box wake NAME`, `box shutdown NAME`,
and Turn on / Turn off on each card of the dashboard's Machines tab. Treehouse never turns a machine off by itself.
- Each machine puts its wired ports (MACs, cable or not) and IPv4 LANs in its signed roster; fed-sync writes every
  machine's last report to `/var/lib/sharedbox/fed/power.json` (0644), so the others still know it once it's off.
- Turn on = a Wake-on-LAN magic packet, sent from a machine on the same LAN (the one asked if it is, else another
  that is on, asked by its root). Wake-on-LAN must be allowed in the BIOS (sharedbox-tune sets it where Linux can
  reach the BIOS) and on the wired port (net-guard, every boot). Wi-Fi can't wake a machine.
- Turn off: root on the asking machine sends a request signed with its roster key (ssh-keygen -Y, namespace
  `treehouse-power`; allowed_signers lines get that namespace added) to the target's sharedbox-web
  (`POST /api/peer/power`, BOXES addresses only), which hands it to sharedbox-admin: signature by the named machine,
  sent from its BOXES address, addressed here, at most 2 minutes old, nonce not seen before (checked in that order).
  The target first tells every machine that is on that it's being turned off on purpose (a "hold"), then powers off
  cleanly 15 s later. If machines are on and none of them could be told (the asking machine counts as told), it
  refuses: they would wake it again within minutes. `box shutdown --force` / "Turn off anyway" overrides that.
- Holds stop net-guard's automatic waking (it wakes a machine that drops off by itself, e.g. after a power cut). A
  hold is carried in the rosters (so a machine that was off at the time learns it; times from peers are capped at
  now + 2 min). It ends when the held machine publishes a roster more than 2 minutes newer than the hold (a roster
  sent in the seconds before it went off, or a clock a little ahead, doesn't count) that no longer carries the hold:
  the held machine keeps its own hold in its rosters until it has booted again, then marks it cleared. `box wake`
  clears it at once on the asking machine. power.json and the nonce file are changed under flock.
- After a power cut, the BIOS's last-state setting (where sharedbox-tune can set it) keeps a held machine off and
  brings back one that was on.

## Next

**Team board across boxes** (interface only, for `box team`). The board (`board.jsonl` plus the inotify wait)
lives on one box, the team's home, recorded as `home=<box>` in the team's metadata. On any other box, `box team`
does `os.execvp("ssh", [dest, "box", "team", *argv])` with the same `ssh_dest()`. A post is one round trip, and
`box team wait` is one long-lived SSH session blocked on inotify there, which costs nothing while idle. SSH
already carries the user's identity, so the board needs no new auth or HTTP API. sbteam needs about 10 lines:
`if team_home != this_box: forward`.

**Placement of new agents.** Keep it in T3:
- Give every user's T3 a home box chosen at invite time by memory headroom (`box boxes --json`). Set it via the
  gate's existing `backend_for()` hook (`rec["box"]`), so the public URL stays the same.
- (Built: federation links each user's T3s on the two boxes, see "Accounts across boxes".)
- Don't migrate live threads: the session state and dev servers stay where they started.

**Later**: `box run --anywhere` for Docker builds (send build context through the mirror and use the far
side's layer cache). Teach `box heavy` to suggest `box run --anywhere` when it would queue for more than
a minute and another box has room.

### Key exchange is automatic (2026-11-15)
Each box serves its public roster-signing key at `/api/peer/key` to the boxes in its BOXES (root config) only.
On its first `fed-sync`, a box pins the key of every BOXES peer it doesn't trust yet (trust on first contact
over Tailscale, which authenticates which machine owns an IP). Pinned keys are never replaced automatically; a
changed key is logged in `fed-status` and needs `sharedbox-admin fed-trust '<line>'` by hand. The manual
fed-key / fed-trust steps above are only needed for that case. A machine that joined with a code never pins this way: every
key comes from the main machine's signed list (docs/joining.md). Still set `BOX_ROLE=secondary` on secondaries.

### Moving the main role (`box machines main NAME`)
Flipping `BOX_ROLE` by hand on two machines is not enough: the roster has no emails (the public front door matches
friends by email through `users.json`), every copy's `home_box` still names the old primary (so the others report
"a local account here, not a copy" conflicts and stop following suspends and limits), and while both machines say
primary every secondary used to apply both rosters. So the move is one command, `sharedbox-admin fed-handover --to
NAME` (`box machines main NAME` for the owner), run on the primary:
1. Preflight, read-only: NAME is in BOXES and answers a signed `main-check` (power request namespace), is a
   secondary, follows exactly this machine (`followed_primaries`), runs the same installed commit (`update.json`;
   `--force` skips that check and nothing else) and already has a copy of every active friend with the same uid whose
   `home_box` is this machine (`sbfed.merge_handover` on the uids and homes it reports). A pending hand-over is
   always refused, with or without `--force`.
2. Under the fed lock (fed-sync's roster write and its account copying take it too, and re-check the role, so a sync
   never republishes the old role or copies accounts mid-hand-over; the role and pending mark are re-checked after
   the lock is taken): a package (`sbfed.build_handover`: `users.json` records, `shared.json`, the skills catalog as
   the files `box skills share` sends, open invite records) carrying a fresh 128-bit secret id is signed with the
   roster key and written to `/var/lib/sharedbox/fed/handover.json` (root:web user 0640). sharedbox-web serves it at
   `GET /api/peer/handover?id=ID` only when the id matches (`hmac.compare_digest`) and the caller's address is
   NAME's; every refusal is the same 404, so the endpoint tells nothing to anyone else (any account on NAME shares
   its address; only root there gets the id). The pending marker (`fed/handover-state.json`, 0600) holds the id, and
   `at` is the package's timestamp (this machine's clock, so both sides compare times from one clock). Rosters
   carry only `sbfed.public_id(id)`, a hash; while the hand-over is pending or stepping down the record says
   `{"to": NAME, "id": hash, "pending": true}` ("handing over"), so `sbfed.handed_over` doesn't re-home anything yet
   and `sbfed.superseded` lets a third machine follow NAME once NAME's roster says it took over from this id.
   The package and the pending marker are built under the account lock (below), with a digest of `users.json`.
3. A signed `take-main` asks NAME to take it. NAME first settles any take-over a crash left behind
   (`handover_recover`), then refuses unless it is a secondary following exactly the sender and no other take-over is
   unsettled (a live job is never replaced, however long it runs). It writes `state: taking` (with the job's unit
   name) and starts `sharedbox-admin fed-take-main` with `systemd-run` (the id lives in its root-only state file,
   never on a command line), then answers at once, well within sharedbox-web's 60 s wait. The job, under the fed lock:
   fetches the package (16 MiB cap), verifies the signature for the sender's name, checks kind, sender, recipient, id
   and age (10 min), and merges the records (refusing the whole thing on a uid mismatch, an active friend it has no
   copy of, or a local record whose `home_box` is not the sender; suspended friends never copied stay on the old
   machine). Then, journaled:
   - backup of `users.json`, `shared.json` and the config (`fed/handover-backup-*`, for a person to look at; the
     newest 5 are kept, older ones are deleted);
   - `state: applying` with the plan, entry by entry (`take_plan`): each account record it changes (old and new),
     the account comments it changes (old text), the group servers, skills (with a digest of their content) and
     invites it adds (only ones not here yet), and the marker `OLD (hand-over)` the group servers are adopted with;
   - the changes: records, comments, group servers (unit files written, not enabled or started; ports anything
     listens on are avoided), skills (through `share_skill`), invites;
   - `state: done` (with `taken`, `at`), the id added to `fed/handover-history.json` (the last 20 completed
     take-overs), then `BOX_ROLE=primary`, then `switched`, then the roster is re-signed.
   Reading the records, planning and writing them happen inside the account lock (`account_lock`: flock on
   `.accounts.lock`, taken after the fed lock, by every read-modify-write of `users.json` in the admin daemon and the
   web portal: sign-ups and invites (the account and its welcome mark in one go), suspend/resume/remove, access,
   limits, fed-sync's account copying), so nothing changes them in between. Removing a friend copies and deletes
   the home outside it (minutes for a big home; the record keeps the name and uid taken until then) and takes it
   only for the final registry write. An error undoes it entry by entry (`handover_undo`): an account record only if it is still the one the
   hand-over wrote, a comment only if it still says `sharedbox`, a group server only if its registry entry is still
   the hand-over's marker (`sbshared.forget_adopted`, which also removes a unit file written before the registry and
   half-written files), a skill only if its content digest still matches (and the half-written copy of one), invites
   by hash. Whatever else changed meanwhile (a friend who signed up, a config setting, a friend's server or skill of
   the same name) stays. Then it records `failed`. Every state write checks it still belongs to this job's id.
   main-check reports `done` only once `switched` is set, and lists the completed ids from the history, so the old
   primary still learns its hand-over finished after NAME handed the role on or got it back.
4. The old primary polls `main-check` (every 3 s, up to 4 min). On `done` it steps down (`fed_step_down`), journaled:
   backup, then `stepping` with the friends NAME took, then `home_box=NAME` on those friends, their comments,
   deleting the moved invites (`gate_delete`), `BOX_ROLE=secondary`, the final `{"to": NAME, ...}` record (pending
   cleared), the re-signed roster and a fed-sync. Each step is idempotent. The result says to move the public site now
   and that `box machines main OLD` on NAME is the only clean undo, and names skill files that weren't text (they
   stay). On `failed`, the marker is cleared and nothing changed. Otherwise the marker stays pending, and every
   fed-sync (whatever the role) asks NAME's `main-check` under the fed lock, first thing, before it publishes a
   roster: done (now, or in NAME's history) steps down; failed, or "a secondary with no record of this id" (the
   take-main never reached it), drops the marker and deletes the package file. A main machine without a record is
   never taken as "never reached": the marker stays. While NAME can't be asked, NAME's roster (with this id's hash
   and `from` = this machine) can still settle it as done, but nothing is ever dropped without NAME's answer. The log
   says which answer it got (no answer, no record, still taking over).
   While pending or stepping down, every account change on this machine is refused with "the main machine is moving
   to NAME right now, try again in a few minutes" (sign-ups, invites, suspend, resume, remove, access, `limits`);
   after 10 minutes (`PAUSE_LONG_S`) the refusal points at `box machines` and `--abandon` instead. Suspend and remove
   are refused too: NAME has the account from before, and this machine follows NAME afterwards (fed-sync would
   resume or re-create it). A removal checks again under the account lock after copying the home (which runs outside
   it), so a package made during the copy never has an account that is then deleted here. At the step-down it
   compares `users.json` with the digest taken when the package was built (the `welcome` mark, cleared by a friend's
   first visit, left out) and names anything that changed anyway (a hand edit; event `main_handover_changed_since`).
   The step-down's notes go into the final hand-over record, so `box machines` shows them, and into fed-sync's log
   when a sync stepped down.
   The state records `asked` just before the take-main goes out and `accepted` once NAME answers it.
   `box machines main --abandon` (owner, on the old primary) drops the marker and stays the main machine only with
   proof NAME didn't take over: NAME's own main-check answer (failed, or no record while a secondary), or, when NAME
   can't be reached and was never asked, a roster from NAME newer than the hand-over's start showing a secondary
   without it (an older roster proves nothing). `--abandon --force` (NAME gone for good) skips that proof, never an
   answer or roster saying NAME took over. It names the machine (`box machines main NAME --abandon --force`) and `box` asks for a yes
   that says what is lost; plain refusals don't suggest it. When NAME didn't answer, abandoning writes the hand-over
   (id, digest, invites) to `fed/handover-abandoned.json` (the last 5); either way it clears `to`/`hid` from the state,
   so the roster stops saying it was handed over. Every fed-sync, before publishing, asks NAME about each one
   (`fed_watch_abandoned`, main-check or NAME's roster): if NAME took it after all, this machine steps down
   (`fed_step_down`, with the saved state) and says so loudly: fed-sync's log, the event
   `main_handover_abandoned_but_taken` with the accounts changed here since, and `box machines`. If NAME says it never
   took it, it is forgotten. If this machine can't step down any more (not the main one), the entry is kept. While
   any is unanswered, `handover_not_ready` refuses a new hand-over (it could make two main machines); with no
   hand-over waiting, `main NAME --abandon --force` again stops asking NAME, only while NAME can't be asked and its last
   roster shows neither the main role nor that hand-over (if NAME answers, the next sync settles it); `box` asks for
   a yes saying that two main machines would not be fixed automatically. A suspend or removal refused after a long
   wait (`PAUSE_LONG_S`, NAME already asked) names `main NAME --abandon --force` and its cost. `public_invite` re-checks the
   pause and mints under the account lock (taking the email off the allow list again if refused), so an invite is
   either in the package or not made. An aborted removal puts the account back in the SSH group only if it is
   active.
   On the old primary the hand-over itself runs as a job too: the admin daemon's `machines main` only checks and
   starts `sharedbox-admin fed-handover-job` (state in `fed/handover-run.json`), and `box machines main` follows it
   with `machines main-status` requests for up to 11 minutes (above the worst case of about 7), so joins, dashboard
   actions and power requests are never held up meanwhile. A run whose job died is reported as stopped.
   Crash recovery (`handover_recover`, at every fed-sync, every main-check and before a new take-over or hand-over;
   under the fed lock, which a dead job no longer holds): on NAME, `taking` whose unit isn't running (after a
   minute's grace) becomes `failed` (nothing had changed); `applying` is undone from its journal and becomes
   `failed`; `done` without `switched` is rolled forward (role switched, roster re-signed). On the old primary,
   `stepping` is redone, and a `handover-run.json` still saying running whose job is gone (a reboot) is marked
   stopped. tests/test_handover.py (CrashSafety) wraps the file primitives (`os.replace`, `os.rename`, `os.unlink`,
   `os.rmdir`, `shutil.rmtree`) and the faked `systemctl`, `usermod` and `gate_delete`, so every durable change is a
   kill point without a hand-kept list. It kills each machine before each one, during the old primary's step-down
   redo, the new one's role switch and its undo, and during recovery itself: once by raising an exception (finally
   blocks run) and once with `os._exit` in a forked process (they don't). The machines then run the real fed-sync and
   must end with exactly one main machine, nothing pending, and every file matching either all of the hand-over or
   none of it. Which files to compare comes from the whole tree of both machines against the snapshot from before
   the run (JSON by value), so a new write anywhere is compared without a list to keep: only the run's own
   bookkeeping (fed state, rosters, hand-over journal and history, backups, locks) may differ when nothing was handed
   over, and only the hand-over's own files when it was. A threaded test runs a recovery against a sign-up and
   checks both land.
5. Every other secondary: `sbfed.primaries` drops primary P's claim only when P has been silent for 15 min, another
   fresh primary's roster says it took over from P, that `at` is not in the future (plus clock skew), and P's newest
   roster is no newer than `at`, so a rogue `from` claim can't hide a live primary. `plan_accounts` gets the peers'
   rosters and turns a copy whose `home_box` is the old primary into a `rehome` (registry and passwd comment) only
   when the old primary's own roster says it handed the role to the upstream primary (ids must match). Two primaries
   that neither supersedes: a secondary goes on following the one it followed before, or neither when it knows none (docs/joining.md,
   "Whom a machine follows"); fed-sync logs it once, `fed-status` and `box machines`
   show it.
Undo: `box machines main OLD` on NAME. Restoring the `handover-backup-*` files by hand only changes one machine;
every third machine's copies already point at NAME and won't move back.
A third machine re-homes its copies only on the old primary's own roster. If the old primary stays off after the
hand-over, the third machine keeps reporting those friends as "not a copy from NAME" conflicts and changes nothing
for them (suspends and limits from NAME wait) until the old primary is back and publishes its roster.
Not moved: homes, group servers' folders, the public site's config and token files, mail and Telegram settings,
the owner account's services. The public site, mail and Telegram should move right away (until then invites and
sign-ups fail); the rest are copies of files the agent makes by hand (rsync while the friends' sessions are
stopped), then the installer on both machines. The public site guard (`sharedbox-admin cloudflare guard`, run by
install.sh before it starts the tunnel connector) refuses when either source says another machine runs it:
Cloudflare's list of the tunnel's live connectors, or another machine's roster from the last 15 minutes whose
`public` names this tunnel id (or `true` from an older version); the roster still says so while that machine's
connector is briefly reconnecting and Cloudflare lists none. This machine's own connector ids since this boot
(cloudflared's "Generated Connector ID" log lines, `journalctl -b`) are not counted: a connector that just stopped
stays listed for about a minute, and machines behind one router share their public address, so the id, not the
address, tells them apart. Exit 0 allows, 10 refuses (the installer disables an already enabled connector unit),
2 means it couldn't tell (the log unreadable while Cloudflare lists connectors, or the check itself failed): the
installer then leaves the unit as it is, so not knowing never switches the public site off.
`install.sh --take-over-public-site` and `cloudflare enable --take-over` override. The crash-fixing agent runs only
on the primary, so it follows the role. When the owner
account changes on a machine to another account that exists there, the old owner account's sb-t3 (t3-managed mark) is stopped and disabled by its own tick
(t3-retired mark, data kept), so the new owner T3 can take the owner T3 port.
