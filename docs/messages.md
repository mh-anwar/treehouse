# What treehouse can send the owner

With `PROBLEM_AGENT=on` (`box problems on`, `box help problems`). The aim: a normal month has no message at all. Agents
start by themselves; the owner hears only what nobody else can decide or do. A message says in everyday words what
happened, what they have to do, and one step. It never has a command, a file name or an error text in it.

## Really the owner

| When | Example |
|---|---|
| The main machine is off for 40 minutes | "birchbox went off at 14:02 and didn't come back by itself. Press its power button, and check that its power and network cables are in." |
| Another machine is off for 2 hours, and an agent couldn't bring it back | The same |
| An agent found that only a person can decide or act: a drive that is dying, signs of a break-in, a full disk where only the owner account's files are left to delete, money, a domain that ran out, who may get in. It asks at once, once a month per problem at most | "The disk in oakbox is failing. It needs a new one, about 60 dollars. Tell any agent: order it." |
| A request that costs money, gives a friend access, deletes something or is a real risk. Asked once; unanswered for 14 days it closes | "bob asks for something: he wants a paid tool, 5 dollars a month. Tell any agent: yes or no to bob's request." |
| An emergency no agent solves (the next table says how soon) | "oakbox is almost out of disk space. No agent could start on it. Tell any agent: show me what takes the most space on oakbox. Then say what may go." |
| A machine's Tailscale sign-in runs out within 21 days, and once more 3 days before. Only a person can switch that off | "oakbox's Tailscale sign-in runs out soon. Then you can't reach it any more, not even its T3. Open https://login.tailscale.com/admin/machines, click the three dots next to oakbox, then Disable key expiry." |
| It has run out, or was taken back: from the machine itself, with a fresh link to sign in, or from the others, who see that it ran out. Not when somebody signed it out | "oakbox is signed out of Tailscale, so you can't reach it, not even its T3. Open (link) and sign in." |
| A machine has the same start-up trouble for more than 3 days in a row | "oakbox may not start again after its next restart. Agents tried for 3 days and couldn't fix it. Tell any agent: what does oakbox need from me?" |

When the main machine is dead and a standby is chosen (`box problems standby NAME`), the first and the emergency ones go
to the phone from there, once per outage.

## How soon the owner hears of an emergency

An emergency is: signs of a break-in, a failing or full disk, no backup for a day, a failed test restore, a security hole
being attacked, the public site's free places used up, a domain about to run out. Each machine looks once an hour; an
agent starts within ten minutes after that.

| What happens | The owner hears |
|---|---|
| The agent sees that only a person can act | At once: its own question, one step |
| No agent can start: every machine refuses, or its own disk is the problem everywhere | 1 hour after it was noticed |
| The agent fails, stops halfway, or says it isn't something it can fix | At the next pass, within 10 minutes; a thread that stopped without a word counts after 15 minutes |
| The agent has been at it for 4 hours, or said "fixed" and it is still there 2 hours later | At the next pass |
| The main machine doesn't read the lists, so nothing can start at all | 2 hours after it was noticed, from the machine itself |
| The agent found a false alarm | Never; `box problems` shows what it said |

Each case, by example:
- **A drive that says it is dying:** the agent checks that a recent backup exists and asks for a new drive, within the first
  minutes. The agent runs on another machine, never on that drive.
- **Signs of a break-in:** the agent only looks, changes nothing, and asks at once unless it can show it's a false alarm.
- **A full disk:** the few GB held back for this are let go within a minute, so T3 goes on, and the list says what grew. The agent
  runs the normal cleanup. If that isn't enough it asks at once which big thing may go.
- **A domain that runs out:** noticed 10 days ahead (registrars renew by themselves before that); the owner renews it where
  they bought it.
- **A payment or subscription that ended:** treehouse can't see accounts at other companies. It notices the result: agents
  of that subscription fail to start or stop, which for an emergency is one of the rows above. Without an emergency nothing
  is sent.

One problem is one message, whoever sends it, until it is over and happens again.

## An agent

| What | Which agent |
|---|---|
| Security findings, one problem per cause, whatever the count | A thread of its own (`lib/sbproblems.py`) |
| A failed service, one of the owner account's servers that keeps failing, updates that fail, coding agents that don't update, critical holes an update closes, a disk getting full, a data drive that isn't mounted or fills up, a passphrase needed after a restart at night, programs stuck on a drive for over 10 minutes, memory that ran out in 3 different hours of a day, T3 Connect set up but not reachable for an hour, three restarts by itself in 14 days, three alike `box issue` notes in 14 days | The same |
| The emergencies above, until one of those rows applies | The same, first in line |
| A machine that started in a fallback mode, wouldn't start again, held its restart, or has a broken recovery path; another machine that is off, in the first 2 hours | The "Machine trouble" thread |
| An update or a restart for security fixes that has waited for several nights, packages that are weeks old | The same, as findings of the security check |
| Crashes in treehouse itself | The "Crashes on ..." thread |
| Every `box request` | The request agent decides: installs it, finds another way, or says what the asker can do. What didn't work is tried again after 1, 6 and 24 hours |

## Silent

The weekly report, the daily digest, "restarted by itself", "is back", an update that was rolled back, what the request
agent did, machines repairing each other over recovery SSH, a friend's stopped server (their own page shows it). All of
it is on the dashboard, in `box problems` or in the logs. Messages about something that is over are marked done.

## Only when asked for

The test alert, the test email, the Telegram test, and the note a machine sends while it is being moved to NixOS.
In Telegram also the answers of the person's own agent: only in a conversation they started or chose there, once it's done
or needs an answer, plus one line when it takes longer (lib/sbtgchat.py). Messages from other people (`box msg`) aren't
treehouse's own, and never reach that agent. Friends get one email before a project of theirs is
archived.

## What the security check no longer reports, and what that misses

Fewer findings must not hide a real one. These rules were removed or narrowed, each with what it would miss now:

| Rule | Now | What it would miss |
|---|---|---|
| Changed files in `/etc` (sign-in, sudo, services) | Not reported when the file is the one the NixOS configuration made | A change made through the configuration in `/etc/nixos` itself. Only root can do that |
| Passwordless sudo | Not reported when it's in the configuration | The same |
| Files removed from `/etc` since the last check | Removed | Somebody deleting a hardening file. What it did is still checked directly for sshd and the kernel, not for others |
| Setuid programs in another system's files | One finding per copy, and none when a root-only folder above keeps every account out | A planted setuid file inside such a closed folder: only root can run it there. Once the folder is opened it shows as the copy |
| Setuid files owned by an ordinary account | Removed | One account's program that lets others act as that account |
| Setuid files on a `nosuid` mount | Not searched (as before) | Nothing: setuid does nothing there |
| World-writable files | Not reported: in other systems' files, behind a root-only folder, empty `.lock` files, files in `/srv` that belong to an ordinary account | A server in `/srv` whose own files any account can change |
| Programs running from a temp folder | Only after 12 hours | Malware there that runs for less. Memory-only programs, reverse shells and new setuid files still count at once |
| Memory-only programs | Not `runc` and `crun`, the container starters | Malware that takes exactly those names |
| Miners | By program name only, not anywhere in the command line | A renamed miner; its connection to a mining port still counts |
| Connections to ports known from mining and chat bots | Not on this machine, the local network or Tailscale | One machine at home controlling another through such a port |
| New SSH keys | Not on friends' accounts | Somebody adding a key to a friend's account to keep access to it |
| `AllowGroups` missing in sshd | Only when a service account has a key that opens a shell | Nothing by itself: accounts still need a key |
| Root sign-in by key, 6 sign-in attempts (passwords off) | Removed (were "low") | Nothing with passwords off; a new key for root still counts |
| Crash dumps of setuid programs | Only when every account can read them | Nothing: the other value lets only root read them |
| Automatic updates off | Only when nobody updated for 14 days | Fixes that wait for up to two weeks |

## Repeated background checks

Ask an agent to show `box problems stewards` on the machine. Each account sees its current reports.
New installs and upgrades only report, even where problem threads are already on.
The owner account can enable local T3 threads with `box problems on` and `box problems stewards on`.
The first switch also enables ordinary machine problem threads. The second sets `PROBLEM_STEWARDS`
locally and follows the usual shared settings policy when machines join or sync. Use
`box problems stewards off` to return to reports. Neither switch stops an existing thread.

Every two minutes the janitor reuses its process list and reads Linux disk counters. Turning the janitor
off also stops sampling. Within 36 minutes the same source must launch new Docker jobs or new
service agents in six samples spanning at least 20 minutes. Writes must reach 15 GB, including
at least six intervals of 500 MB. One big build or a parallel burst alone stays quiet.

For rootless Docker jobs, the janitor follows the recorded client process and its parents to the
agent, even when T3 started it in another scope. It links a service only by direct ancestry or when
the agent folder and a bind mount both point into the matching live service folder. Otherwise the
report names the agent folder and omits pause instructions. Pause only the triggering checker when
idle. Stopping an individual agent can leave the checker free to start a replacement.

Job counters measure writes per container. When a scope disappears and only one source is visible,
the parent slice covers final writes. It may include other heavy work. Direct service agents use
account writes. Verify the cause before acting. Jobs entirely between samples, missing client labels,
unreadable folders or missing disk accounting can leave gaps.

With both switches on, the next local T3 pass opens a thread in the account running the service.
After another 30 minutes of continued activity the machine owner can get a separate advice thread
if another account's chat spent at least 1% of three heavy intervals waiting for disk, one recently.
The watcher never pauses anything or sends messages. The agent requests one decision before sending
a proposal with a draft message and, for eligible background checks, pause and undo instructions.
Databases and servers in use stay running. Each account starts at most one thread per service in the
retained problem history and counts starts against the local three-per-day budget.

### A checker that keeps up

Keep only the newest revision per project and branch. Immediately before starting, compare it with
the current branch tip and skip superseded work. Reuse one prepared checkout and dependency cache.
Hold one lock across checkout, build and test. If work arrives meanwhile, replace the pending revision
and check it once after the running job finishes. Publish results against the exact revision tested.
