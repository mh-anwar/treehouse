# The merge queue (`box team merge`)

Several agents finish changes at the same time. The queue puts them together in a private copy, runs the project's checks once on
the result and lands exactly that commit. It is off until a project turns it on. The contract with the other parts of team work
is [team-work.md](team-work.md); the code is `lib/sbteammerge.py`, and `lib/sbteamchecks.py` for choosing and running checks.

| Command | What it does | Pushes |
|---|---|---|
| `box team merge submit ID...` | Queues a task's published commit | No |
| `box team merge withdraw ID...` | Takes it out again | No |
| `box team merge preview [ID...]` | Order, checks, why more is checked, what waits and why. Changes nothing | No |
| `box team merge check [ID...]` | Builds the next batch and runs its checks | No |
| `box team merge check ID --focused` | A worker's own quick check: only what the changed files need. No permission to land | No |
| `box team merge land [ID...]` | Checks and lands, batch after batch | Yes, where the project allows it |
| `box team merge status` | The queue, who is merging now, and what it saved | No |

All take `--json`. `--repo` names another repository than the team's (an address, or a folder whose `origin` it is), `--target`
another branch than the main one, `--budget` how many test runs one command may use.

## Turning it on

The project has a file `.treehouse/checks.toml` on the target branch:

```toml
version = 1
land = "push"                  # leave out: only checking. "hosted": the host's own merge queue
targets = ["main"]             # the branches changes may land on
required = ["suite"]           # every candidate runs these, always
first = ["types"]              # quick ones that run before the others
shared = ["lib/common/**"]     # a change here is checked widely
toolchain = [["node", "--version"]]

[checks.suite]
run = ["python3", "-m", "unittest", "discover", "-s", "tests"]
runner = "unittest"            # unittest, pytest, node, jest, vitest, go, cargo or plain
timeout = 1800                 # seconds, without the wait for a turn

[checks.types]
run = ["npx", "tsc", "--noEmit"]
runner = "plain"
dir = "ui"
portable = true                # may run on another machine

[checks.ui]
run = ["npx", "vitest", "run"]
runner = "vitest"
dir = "ui"

[paths]
"ui/**/*.js" = ["ui"]
"docs/**" = []                 # nothing beyond the required ones
```

Also possible: `wide` (what "checked widely" runs; default: every check), `batch` (default 16), `budget` (default 12 test runs),
`flaky` (`"hold"` or `"allow"`).

- The file is read from the commit the target is at, never from the change. A change to it is checked by the old one, widely.
- It is read strictly: an unknown key, a check that isn't there or an unclear pattern means nothing can be checked, and the
  command says why. An unreadable list is never an empty one.
- Patterns are exact. `*` stays in one folder, `**` is any number of folders: `ui/*.js` is not `ui/logo.svg`.
- Commands are lists, run without a shell. Nothing from the board is ever run.

## What gets checked

The paths come from the difference itself; a rename counts as the old and the new path. Everything in `wide` runs as well when a path has
no pattern, or is a lock file, build configuration, a shared path, a symbolic link, a submodule or the list of checks; when a task
changes a file it didn't announce or provides an interface to others; and when a chosen check found no tests.

A check passes when its runner says so and a test ran. "No tests found" is never a pass: pytest and unittest exit with 5, other
runners with 0, so their output is read too. `plain` is for programs that aren't test runners, and only their exit code counts. A
custom reporter that hides the number of tests makes a check fail for that reason.

A long queue or a deadline changes the size of a batch (a deadline halves it), never what is checked.

## Order

A task is ready when its build is published, its review passed or isn't needed, and everything the plan says it waits for (`needs`,
`requires`) is done or goes before it in the same batch. Stacked work is recognised by its history: a change that contains another
task's commit never lands before that task, declared or not, and one on an older version of it has to be brought up to date.
A `parent` in the plan only groups tasks and holds nothing back. Independent tests from the review are merged and landed with the build they belong to.

## When something fails

- **Conflict:** back to its builder with the files. The rest goes on. A change that only conflicts with one before it in the batch
  gets its turn after that landed.
- **A check fails:** the same candidate runs that check once more. Fails again: the batch is split until the change is found, within
  the budget. It goes back with the command and the end of its output (sign-ins and home folders removed). What needs it waits.
- **Failed, then passed:** held, both results kept. `flaky = "allow"` lets it through.
- **The target fails too:** everything is held and nobody is blamed.
- **The machine ran out of memory, or the budget is used up:** held, nobody is blamed.

A returned task is `blocked` on the board, so its agent hears of it as usual, and its attempt ends as failed. Where the account that merges
may not end it, the message says how the builder does. After a new commit: `submit` again. The candidate
stays in the private copy under `refs/failed/`, the full output in the folder the command prints.

## What makes a landing safe

- One run per repository and target. It renews its claim while it works; a run that died is noticed at once by the same account, and
  after 15 minutes by others.
- A green result counts for this exact commit, base, choice of checks and toolchain, only in the account that ran it. Notes on the
  board are news, not proof: every teammate can write there. When the target moves, everything is built and checked again.
- Right before the push the board confirms, under its lock, that every task still has the same commits and verdict. The remote takes the
  push only while the target is where it was tested. Nothing is ever forced over somebody's work.
- A task is done only when the remote has the tested commit on the target. After a lost answer the next `check` or `land` looks there
  first. While a task is queued, `box team done` refuses it.
- The queue pushes with the account's own rights, and the host's protections and approvals apply.

## With the host's own merge queue

With `land = "hosted"` nothing is pushed from here. `land` finds the open pull request whose head is exactly the task's commit, hands it to
GitHub's merge queue and records the result on a later call, once the merged commit is on the target. If the branch has no merge queue it stops,
because "merge" would then mean at once and untested.

## Limits

- Checks run code from teammates as the account that calls `check` or `land`, like running their branch by hand. Working copies
  keep accidents apart; they are no wall against a teammate who means harm.
- Submodules aren't fetched into the working copy.
- Ignored files (installed packages) stay between the checks of one candidate; tracked and new files are put back.
- "Fewer than one each" in `status` compares test runs with the number of landed tasks. It doesn't count focused checks.
