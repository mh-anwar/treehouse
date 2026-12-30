# The merge queue (`box team merge`)

Several agents finish changes at the same time. The queue puts them together in a private copy, runs the project's checks once on
the result and lands exactly that commit. It is off until a project turns it on. The contract with the other parts of team work
is [team-work.md](team-work.md); the code is `lib/sbteammerge.py`, and `lib/sbteamchecks.py` for choosing and running checks.

| Command | What it does | Pushes |
|---|---|---|
| `box team merge submit ID...` | Queues a task's published commit | No |
| `box team merge withdraw ID...` | Takes it out again | No |
| `box team merge preview [ID...]` | Order, checks, why more is checked, what waits and why. Changes nothing | No |
| `box team merge check [ID...]` | Builds the next batch and runs its checks. Fine only if every task named passed, and is still the same at the end | No |
| `box team merge check ID --focused` | A worker's own quick check: only what the changed files need. No permission to land | No |
| `box team merge land [ID...]` | Checks and lands, batch after batch | Yes, where the project allows it |
| `box team merge status` | The queue, who is merging now, and what it saved | No |

All take `--json`. `--repo` names another repository than the team's (an address, or a folder whose `origin` it is), `--target`
another branch than the main one, `--budget` how many batches one command may test, the parts of a failed one included.

Every command starts from the remote and the board as they are, and `land` runs everything a batch needs right then, also when `check`
has just done so. When anything moves meanwhile, it starts over. No good result is kept, only failures and pushes: a kept result needs a
rule for every way it can grow old, and one missing rule lands something nobody checked. That costs runs, and is easy to get right.

## Turning it on

The project has a file `.treehouse/checks.toml` on the target branch:

```toml
version = 1
land = "push"                  # leave out: only checking
targets = ["main"]             # the branches changes may land on
required = ["suite"]           # every candidate runs these, always
first = ["types"]              # what runs before the others: quick ones, or a build they rest on
shared = ["lib/common/**"]     # a change here is checked widely

[checks.suite]
run = ["python3", "-m", "unittest", "discover", "-s", "tests"]
runner = "unittest"            # unittest, pytest, node, jest, vitest, go or exit-code
timeout = 1800                 # seconds, without the wait for a turn

[checks.types]
run = ["npx", "tsc", "--noEmit"]
runner = "exit-code"           # not a test runner: its exit code is proof enough
dir = "ui"

[checks.ui]
run = ["npx", "vitest", "run"]
runner = "vitest"
dir = "ui"

[paths]
"ui/**/*.js" = ["ui"]
"docs/**" = []                 # nothing beyond the required ones
```

Also possible: `wide` (what "checked widely" runs; default: every check), `batch` (default 16), `budget` (default 12),
`flaky` (`"hold"` or `"allow"`).

- The file is read from the commit the target is at, never from the change. A change to it is checked by the old one, widely.
- It is read strictly: an unknown key, a check that isn't there or an unclear pattern means nothing can be checked, and the
  command says why. An unreadable list is never an empty one.
- Patterns are exact. `*` stays in one folder, `**` is any number of folders: `ui/*.js` is not `ui/logo.svg`.
- Every command has one name. Two checks with the same command in the same folder make the file invalid.
- Commands are lists, run without a shell. Nothing from the board is ever run.

## What gets checked

The paths come from the difference itself; a rename counts as the old and the new path. Everything in `wide` runs as well when a path has
no pattern, or is a lock file, build configuration, a shared path, a symbolic link, a submodule or the list of checks; when a task
changes a file it didn't announce or provides an interface to others.

A check passes when its program ends well and its results show at least one test that passed. Those are the results a runner writes for
machines; what it prints is only for people. The queue asks for them itself, by adding options to the command:

| `runner` | Results | The command |
|---|---|---|
| `pytest` | From a small plugin of the queue's own | Takes pytest's options at its end |
| `unittest` | From a small runner of the queue's own | `python3 -m unittest ...`, with any Python |
| `go` | `go test -json` | `go test ...` |
| `node` | From a small reporter of the queue's own | `node --test ...`, Node 18.17 and newer |
| `jest`, `vitest` | JSON | Takes the runner's options at its end |

Tests that contain other tests don't count themselves, and only the word "passed" does: not skipped, still to do or expected to fail. For
every other program (Cargo, `make test`, a script) the project says with `runner = "exit-code"` that its exit code is proof enough.

Checks run on this machine, through the check queue where there is one. The time limit starts when the check does.

What a change needs is worked out for that change by itself. In a batch the needs add up; after a split none is lost.

There is one order, wherever checks run: the `first` steps, then the others as the file lists them, then the required ones. That holds for
a batch, on the target itself, for a check that has to run because it failed before, and for `--focused`. What a `first` step makes has to be in
`.gitignore` to be there for the others: other new files are cleared away between two checks.

A long queue or a deadline changes the size of a batch (a deadline halves it), never what is checked.

## Order

A task is ready when its build is published, its review passed or isn't needed, and everything the plan says it waits for (`needs`,
`requires`) is done or goes before it in the same batch. Something it needs that landed has to be on the target still. An interface nobody provides and a file somebody else
has locked hold it too. A `parent` in the plan only groups tasks and holds nothing back.

A commit belongs to one task. The history of a change and of its independent tests is looked at: work of another task may be in it only when
the plan says that this one needs that one, and then it lands with or after it. Otherwise it is held, and `status` says how to go on: say
the need, cancel one of the two tasks, or publish the change without the other work. Two tasks with the very same commit are always held
until one is cancelled. Withdrawing alone isn't enough: that task still stands for the commit, perhaps with a review that failed.

What a task needs has to be on the target by its commits, whether it landed here or was closed with `box team attempt finish`, and still
at the moment of the landing. A need that was cancelled, or that landed in another repository, has to be taken out of the plan. Tests
somebody has started and not published hold a task; published ones are merged and landed with the build they belong to. A change on an
older version of what it needs has to be brought up to date.

## When something fails

- **Conflict:** back to its builder with the files. The rest goes on. A change that only conflicts with one before it in the batch
  gets its turn after that landed.
- **A check fails:** it runs once more on the same files. Fails again: the first half of the batch is tried by itself, and so on, until
  something passes and lands or one change is left. Then everything starts over with what is there. The one that is left goes back with the command and the end of its output (sign-ins and home folders removed). What needs it waits. Only the commits and
  the submission that were checked go back: something submitted in the meantime keeps its place.
- **Failed, then passed:** held, and not tried again. `flaky = "allow"` lets it through, if it passes for the one who lands, in that very run.
  `box team merge land ID` lands others meanwhile.
- **What failed isn't forgotten.** Every failure is written down the moment it happens, for exactly the files that were checked. The same files
  don't get through later: not with another selection of checks, another budget, other commits, another account or another base.
- **The target fails the check too:** nothing is returned, and the check is written down for the target's files. Nothing lands on a
  target with these files any more, not even what never needed the check, until the check passes there, which every command tries first, or the target has
  other files. Whoever looks after the target has to repair it: by hand, or with a change that passes the check itself. `box team merge land ID`
  lands just that one. What fails meanwhile is written down for its files like any other failure, and whatever is built on these files
  has to pass that check too, also after the trouble is over.
- **The target moved during the checks:** nothing is returned for what it did to the old one. Everything starts over.
- **The check that failed is gone from the project's list:** held, since nothing can show now that the files are right. Put the check back, or
  publish the change with other files.
- **The machine ran out of memory, or the budget is used up:** held, nobody is blamed.

A returned task is `blocked` on the board, so its agent hears of it as usual, and its attempt ends as failed. Where the account that merges
may not end it, the message says how the builder does. After a new commit: `submit` again. The candidate
stays in the private copy under `refs/failed/`, the full output in the folder the command prints.

## What makes a landing safe

- One run per repository and target. It renews its claim while it works; a run that died is noticed at once by the same account, and
  after 15 minutes by others.
- The commits of every task, build and tests, are fixed when the candidate is made, and what passed is pushed at once.
- Right before the push the board is asked again, under its lock: the same submissions, commits, verdicts, plans and dependencies, and
  no work of a task that isn't part of it. Anything different starts over with a new candidate. So does every landing: what is left is planned
  again from the target and its list of checks as they are then.
- From then until the push has ended, the board refuses changes to the attempts, reviews and plans of these tasks, and says how to go on. A
  task is done only if what landed is still its current commit and approved. If not, it goes back with the reason.
- Files are checked out exactly as they are stored. A project that needs a filter such as Git LFS is refused, with the reason.
- Everything goes to one address, looked up once. Of the account's git settings only how it signs in and connects is used, never one that
  sends a push elsewhere. A folder with a checkout stands for its `origin`, if it fetches from and pushes to that one address; else
  `--repo` has to say which is meant. A repository somebody works in is refused.
- The remote takes the push only while the target is where it was tested. Nothing is ever forced over somebody's work. The queue
  pushes with the account's own rights, and the host's protections and approvals apply.
- After a lost answer the next `check` or `land` asks the remote first. It needs neither the list of checks nor the branch for that.

## What the board proves, and what not

Every teammate can write any line on the board by hand. So a landing on it is only a note. Each account looks at the real remote itself, and
a task is done for it once every commit of that landing is on the target. For the team's own repository this happens by itself. For
another one, `box team merge status --repo ADDRESS` does it, and accounts that merged there look again on every `status`. Until then the
landing shows as unconfirmed, tasks that need it wait, and `box team wait` goes on waiting. What was seen stays: no later line takes a
landed task back.

While a task is queued or being pushed, nothing else finishes it: `box team done` and `box team attempt finish` or `cancel` are refused
until `box team merge withdraw`.

Somebody who writes the board by hand **can't**:
- finish a queued task without its commits being on the target, by a landing or by `done`;
- make the queue land something that didn't pass every check it needs, in that very run;
- change what lands after it was judged, or send it to another repository.

They **can**:
- write a verdict or a published commit in somebody else's name. The queue believes the attempts and the review as the board has them, so
  a review is as strong as the trust among those who can write there;
- hold others up: take the claim, return or withdraw changes, lock files;
- take a failure off the board that was written down, so that the same files are checked again;
- mark a task done that isn't in the queue.

Whoever may push to the repository can land without the queue anyway. Protect the branch at its host where that matters.

## With a host's own merge queue

The queue doesn't hand changes to a merge queue such as GitHub's. That one may squash them, and it decides later and elsewhere, so the
commits that were judged here couldn't be found on the target, and a change taken back in the meantime could still land. In such a
project leave `land` out: `check` tests the changes together, and people or agents use the host's queue as before.

## Limits

- That at least one test passed is there to notice a check that ran nothing at all. It doesn't judge how well a project's own command
  chooses its tests. With a filter in it, a test can count although all that was in it was left out: in Go a parent whose parts the filter
  doesn't match, in pytest one whose only subtests were skipped. Don't put filters into required checks.
- Vitest, and Jest before version 30, report a test that is expected to fail, and does, as one that passed.
- Checks run code from teammates as the account that calls `check` or `land`, like running their branch by hand. Working copies
  keep accidents apart; they are no wall against a teammate who means harm.
- Submodules aren't fetched into the working copy.
- Whether a repository on another machine has a checkout can't be seen from here. Git refuses such a push unless its people changed that.
- An address that only works through a rewriting rule in the git settings has to be given in full.
- Ignored files (installed packages) stay between the checks of one candidate; tracked and new files are put back.
- "Fewer than one each" in `status` compares test runs with the number of landed tasks. It doesn't count focused checks.
