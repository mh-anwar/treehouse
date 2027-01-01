# How checks take turns

Ask an agent to run `heavy --queue` to see why your checks are waiting. They start by themselves.
The report shows how many slots the machine is using and how many checks are waiting. Only your
own checks have individual entries. Agents can use `heavy --queue --json`.

The queue starts in **report mode**. It continues to admit the account with the fewest running checks,
oldest first on ties. When a slot opens it also asks which check the new rules would admit from that
same queue. The report counts differences since the service started. The comparison log gives the reason,
job class and slot cost. It cannot predict when a different order would have finished.

## How the new rules work

- The account using the fewest slots gets the next turn. Every project and coordinator on this machine
  shares that account's total. A grant counts immediately, even before the program resumes. A check's
  workers share its grant. Agent sessions have a separate budget.
- A foreground terminal request can win a tie once per account in 30 seconds. The kernel must show
  both the terminal's foreground process group and a session for that account. A background service,
  an agent with its own terminal outside a sign-in session, or a request with no such evidence gets
  ordinary service. A terminal alone cannot prove a person is present.
- Once a check has waited 120 seconds, the oldest eligible place in line goes first. Each account can
  take one such turn every 120 seconds across all projects. The interval starts when the check gets its
  slots. While it waits for enough slots to open together, a wide check keeps its place. Ordinary turns
  continue between grants. A running check always keeps its slots, so a wait can exceed 120 seconds.
- A single account can use every slot. Nix builds, virtual machines and job containers still count by
  measured use, up to half the slots. The existing limit on how long a check holds its slots still applies.

### Within one turn

An agent can use `heavy --frees 3 --priority high -- CMD`. The count is the number of distinct
unfinished tasks that could start once this one finishes. The helper
`sbcheckfair.ready_dependents(plan["rows"], task_id)` counts a blocked row once if this task is its
only remaining prerequisite. It ignores indirect dependencies and caps the count at eight.
The coordinator supplies the hint. The service never opens a team's files.

The queue chooses the account, class and width before reading those hints. Inside that group it uses
the count, then priority (urgent, high, normal, low), then arrival time. Give speculative work low
priority. If a check moves forward it spends the earlier place in line. The displaced check keeps
its real arrival time for ageing. After three skips, the oldest eligible check goes first.
Hints are local to the machine that receives them.

### Other machines

The usual automatic route still gets first choice. Explicit `heavy --anywhere` still uses `box run`
for portable checks. Only use it for tests that need no local servers or databases.

With the new rules on, the fallback for a type check or lint that changes no files also considers
whether a wide check fits here. It needs a recent successful comparison whose measured time including
copying beats even the estimated local wait. The estimate uses the last batch duration for each running
account and width, less time already spent, and takes the earliest release. Missing evidence means the
fallback stays here. The existing survey scores reachable machines and accounts for pending work.
A candidate needs a current queue report, no waiters, and enough slots for the check at that machine's
size. Reports expire after 60 seconds. The destination still checks admission when the command arrives.
A survey reserves no remote slots. Travel times and available capacity can change.

## Replay

Run `python3 tests/checkq_sim.py` separately. The script advances a simulated clock through arrivals,
exits and ticks of the actual queue. It starts no processes and uses no live machine data.
Times below are seconds. Percentiles use nearest rank. Use is completed slot-seconds divided by
elapsed seconds times slots. Work lists completed slot-seconds per account in account order.
A single number means both orders gave the same result. Arrows show existing order to weighted order.

| Workload | Interactive p50 / p95 | Elapsed | Use | Longest batch wait | Work by account |
|---|---|---:|---:|---:|---|
| 24 checks of 60 seconds, then three arrivals | 59 / 59 | 122 | 98.77% | 62 | 1440, 2, 2, 2 |
| Same after recent demand, including warm-up | 59 / 59 | 132 | 91.98% | 62 | 1450, 3, 2, 2 |
| One account alone | — | 120 | 100% | 60 | 1440 |
| Four busy accounts | — | 80 | 100% | 63 | 240, 240, 240, 240 |
| Mixed weights | — | 10 | 98.75% | 4 → 5 | 44, 24, 5, 6 |
| Steady arrivals and a wide build | 0 / 7 → 0 / 6 | 182 | 57.69% | 11 | 60, 90, 90, 90, 90 |
| Interface and three independent requests | 9 / 9 | 17 | 82.35% | 11 | 50, 2, 2, 2 |

The cold burst fills all 12 slots before anyone else arrives. Neither order can start another check
until second 60. With mixed weights the heavier account's longest wait rises from four to five seconds
while the lighter account's falls from four to three. With the interface first, its dependents can start
at second 15 instead of 17. The longest waits across the four accounts stay at 11, 9, 9 and 9 seconds.

**Keeping a slot free stays off.** In the separate trial, a foreground arrival from another account
in the last five seconds can delay a new one-slot batch check for one second when it would fill the
last slot and the previous batch of that width took at least ten seconds. The queue rechecks on its
next tick or admission. In the warm replay, including the initial terminal request, p50/p95 fell to
0/4 seconds. The three newcomers waited 0, 2 and 4 seconds. Total time rose from 132 to 137 seconds,
use fell to 88.63%, and the longest batch wait rose to 67 seconds. Work per account stayed the same.

### Long queues and background agents

On a machine with 12 slots, one account submits the whole batch at second zero. At second 200
three other accounts each submit one five-second check. The table compares their longest wait under
the existing order, the earlier trial with unlimited age priority, and the revised trial. All three
newcomers waited the same time in each run, so their p50 and p95 equal the longest wait. Elapsed
time, use, longest batch wait and work below are for the existing and revised orders, which matched.
Each newcomer completed five slot-seconds of work.

| Batch | Existing | Unlimited | Revised | Elapsed | Use | Longest batch wait | Batch slot-seconds |
|---|---:|---:|---:|---:|---:|---:|---:|
| 60 × 60 s | 40 | 100 | 40 | 305 | 98.77% | 245 | 3600 |
| 120 × 60 s | 40 | 400 | 40 | 605 | 99.38% | 545 | 7200 |
| 180 × 60 s | 40 | 700 | 40 | 905 | 99.59% | 845 | 10800 |
| 300 × 60 s | 40 | 1300 | 40 | 1505 | 99.75% | 1445 | 18000 |
| 1200 × 10 s | 10 | 800 | 10 | 1005 | 99.63% | 995 | 12000 |

The separate agent runs give **no terminal priority** to any check. The replay reports p50, p95
and maximum wait for accounts that first arrive after second zero under `newcomers`. These waits
are separate from the interactive percentiles.

| Agent workload | Newcomer p50 / p95 / max | Elapsed | Use | Longest batch wait | Work by account |
|---|---|---:|---:|---:|---|
| Steady arrivals and a wide build | 0 / 7 / 9 | 182 | 57.69% | 11 | 60, 90, 90, 90, 90 |
| 180 × 60 s, three newcomers | 40 / 40 / 40 | 905 | 99.59% | 845 | 10800, then 5 each |
| 120 × 60 s, twelve newcomers | 40 / 45 / 45 | 610 | 99.18% | 550 | 7200, then 5 each |
| Two slots, one newcomer | 20 / 20 / 20 → 80 / 80 / 80 | 185 | 98.65% | 125 → 120 | 360, 5 |

The steady stream loses the one-second p95 improvement seen with foreground terminals.
On two slots the revised rule **adds 60 seconds to the newcomer's wait**. The first account starts
120- and 180-second checks and queues a 60-second check. Another account arrives at second 100
with a five-second check. At second 120 the queued check wins its age-based turn, so the newcomer
starts at second 180. Both orders finish at second 185. This trade-off is one reason to keep the
new rules in report mode.

## Deployment notes for agents

Fresh installs, newly linked machines and upgrades start in report mode unless machine settings
override it. No migration or new service is needed. Use the existing NixOS settings mechanism at
the next switch. The policy is local to each machine.

```nix
services.treehouse.settings = {
  CHECK_FAIR = "report"; # "on" applies weighted order, "off" keeps the previous order without comparisons
  CHECK_HEADROOM = "off"; # "on" includes the separate trial in report or weighted mode
};
```

The original recovery file stays at the same path and is now root-only. Recovery accepts old rows,
and checks process start time when present. The public summary contains totals. Each account's private
file carries only its own process numbers and wait reasons. The service never uses those files for
recovery. The queue leaves `systemd-run` alone so its connection stays open. The job counts once it
becomes `sharedbox-heavy-run`, which starts nothing before its turn. A live start always counts as new,
even when it reuses a launcher process. Only scans check process age. They leave older work running
unless the heavy job is still waiting to start its first child. Shutdown completes the current round
of admissions before releasing the remaining waiters.

## Disk pressure during builds and backups

Treehouse asks Restic to skip its progress estimate when the installed version supports that option. The estimate walks the source tree a second time. File selection, exclusions and the final snapshot report stay the same. Older versions keep their normal behavior.

The queue compares the chat service’s ten-second average with the fraction of time it
spent fully stalled during the latest sample (normally five seconds). It uses the higher
reading and requires chat traffic on the same drive. A reading of 10% can activate the
shared Docker write budget. At 25%, the queue also checks for severe contention.
Missing or reset counters and long gaps leave only the ten-second average.

Docker test and build jobs share a 16 MiB/s write budget per drive when two consecutive
samples exceed that total while chat stalls. Each participating writer must reach 1 MiB/s.
A job writing less than 1 MiB/s and less than half its share for 30 seconds gives up
its share, even if it still writes logs. This lets the remaining builds use the capacity.
Severe stalls can briefly reduce the budget to 8 MiB/s. Existing operator limits take
precedence. This policy does not apply to databases or servers.

A running `heavy` job can briefly yield its writes when chat is severely stalled.
The queue verifies the admitted wrapper, account, process start time and individual job scope.
Two consecutive samples writing more than 8 MiB/s qualify for an 8 MiB/s limit on that job and
drive. Missing per-job counters or a pre-existing write limit prevent intervention. The limit
lasts at most 20 seconds during normal operation and ends earlier if contention stops. A job
can receive only one read or write limit per drive in two minutes. The queue never applies it
to an entire account or slice. No settings change is required on installation, joining or upgrade.

The queue can temporarily limit reads by the local backup service when Dream or T3 is waiting on the same drive. It checks for the Restic backup command. Database copying, repository setup, pruning and restore do not trigger this limit. Each sample requires disk traffic from chat on that drive and at least 25% full I/O pressure for the chat service. Pressure is measured for the service as a whole, so the drive match is an estimate.

After two busy intervals, the queue limits a reader doing at least 2,000 reads per second to 1,000. Otherwise, a reader doing at least 32 MiB per second can be limited to 16 MiB per second. When chat stalls on the same drive, a Restic backup, an admitted `heavy` job or a Docker build or test job reading above 8 and below 32 MiB per second can briefly yield at 8 MiB per second. For a `heavy` job with sustained writes, the write limit takes priority over this smaller read limit. Docker jobs keep their separate shared write budget. Only one limit applies. Existing limits on the selected field take precedence. The queue normally removes its limit within 20 seconds, earlier if the stall or reads stop. It waits at least two minutes between interventions. It retries a failed reset while the same control group and value remain. An abrupt queue crash can leave that limit in place until the service exits. Disabled and observation-only queues make no changes.

Automatic copies of chat databases in SQLite WAL mode can yield for 40 milliseconds after each 4 MiB during a machine-wide I/O stall. Intentional delays total at most one minute per changed database. The read snapshot stays consistent, which may temporarily increase the size of the write-ahead log. Databases using a rollback journal are copied without pauses to avoid holding up writers.
