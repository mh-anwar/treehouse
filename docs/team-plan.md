# Team plan: what is ready, what is blocked and why

`box team plan` reads a team's board and says which tasks can start, which wait, for what, and in which order the ready
ones help most (#316). It starts no agent, calls no provider and changes nothing. The code is `lib/sbteamplan.py`; how the parts of
`box team` fit together is in [team-work.md](team-work.md).

## Commands

```bash
box team task "API schema" --provides api-schema --paths 'api/**' --accept "Every field has a type"
box team task "Registration form" --requires api-schema --paths 'web/form/**,web/form.css' --priority high
box team update 7 --needs 3,4            # each option replaces what was there; "" clears it
box team plan                            # the preview; --json for programs
box team plan --free 3                   # also: what to start with room for three more agents
box team claim 7 --seen 41               # refuse if its plan changed after version 41 of the board
box team update 7 --draft docs/specs/form.md
box team plan --review 7 --base main     # how deep the review of a published task should go
box team freeze "Demo at six"            # new work waits, started work goes on
box team freeze "Hand-in tonight" --deadline   # only broad new work waits
box team unfreeze
box team plan off                        # no suggestions, and needs hold nothing back; "on" brings them back
```

Quote patterns, or the shell replaces them. Options of a task: `--parent`, `--needs`, `--paths`, `--provides`, `--requires`,
`--kind` (code, test, review, docs, research), `--priority` (low, normal, high, urgent), `--accept` (once per sentence). All are
optional.

## What holds a task back

- **Needs.** Every task in `needs` has to be done.
- **Interfaces.** A name in `requires` stands for every task that `provides` it, wherever and whenever it was added. With
  several providers all of them have to be done. With none, the task is unclear until somebody says who provides it.
- **Locks.** A lock on a file this task expects to change, unless whoever claims it holds the lock.
- **A freeze**, or a deadline when the work is broad.

An overlap of paths alone never blocks: the preview only says so. Two tasks with separate files in one folder don't overlap.
Missing paths are shown as unknown, not as safe. Reviews and research change no files, so overlaps and locks don't concern them.
A parent only groups tasks. Circles are refused when a change would make one, and shown when a hand-made board has one.

In a path `*` stays within a folder, `**` doesn't, `?` is one character, and everything else is literal (also `[id]`). A plain
folder name stands for what is in it.

A claim is checked against the newest board under its lock, so a preview may be old without harm. Claims of tasks without a
plan behave as before, except during a freeze, which holds back every task nobody has started. Taking over started work stays possible.
There is no way to force a claim: change what the task needs, so the board says why it could start.

A treehouse from before the plan, or a line written by hand, can still put a claim on the board that the rules would have refused. The
preview shows such a task as unclear, with the reason at the time, until it is released, finished, or claimed again by its owner when
nothing is in the way.

Finished work that others build on can't be released: opened again it would block them, or close a circle. Add a new task for the
correction, or take it out of what they need first.

## The order

1. Priority. Three ready tasks per account can go ahead because of it; the rest of that account's rank as normal, so marking
   everything urgent gains nothing. Urgent work it started already counts too, until that is done and another account had a turn.
2. Whose turn it is among the accounts that added the tasks: the one with less started or ahead goes first. However many tasks
   depend on it, an account gets no extra places.
3. How many tasks wait only for this one, then how many wait for it at all. This is a hint, not a promise about finishing sooner.
4. How long it has been ready, counted from when the last thing it waited for was done.

Once a task has been ready for an hour it can also get one of the turns kept for old work: one start in four goes to the one
ready longest. With `n` older ones before it, it comes up within `4 * (n + 1)` starts, whatever else arrives. The order is a
suggestion inside what the check queue and placement allow; it buys no machine time.

`--free N` leaves work that may touch the same files as something running or already picked in a list of its own, `overlapping`.

## Draft specs

While a task waits, somebody may write its spec, but only once everything it builds on, finished or not, has published a revision; before
that it would be a guess. Work that was done by hand, without an attempt, has none. The board keeps the file's path and the revisions it was written for. When one of those changes, or the task gets another
dependency or needs something nobody provides, the draft is shown as out of date. A draft is no claim: the real work still waits until its needs are done.
Drafts come after all ready work, and `--free` never gives them the last free place.

`--review` compares the published commit with the accepted base (a branch, or a full commit id) in the team's repository: the files that really changed, and what the
base changed meanwhile. The review is `full` when files are outside the plan or unknown, there are more than ten, the base or another
open task touches the same ones, or others build on an interface it provides. Otherwise it is `short`. Run it again when the base
moves. It is advice, and no required check is skipped because of it.

## Freeze and deadline

Both need a reason, which every refusal repeats. The newest one counts. Under a deadline, broad means more than eight paths, or a
pattern that covers the whole project or a top folder (`**`, `lib/**`, `*/x.py`). Tests, reviews and research, tasks of high or
urgent priority, and tasks with unknown paths can still start. Checks and reviews before a merge stay as they are.

## The JSON

`box team plan --json`. Fields may be added; these keep their meaning.

| Field | Meaning |
|---|---|
| `version` | The last event the plan has seen (`claim --seen` takes it) |
| `freeze` | `null`, or `{"mode": "freeze" or "deadline", "why", "by", "ts"}` |
| `suggestions` | `false` after `box team plan off`: then no row has a rank |
| `rows` | One per task: ready by rank, then `clarify`, `draft`, `blocked`, `active`, `done`, each by number |
| `suggest` | Only with `--free`: `{"start", "overlapping", "draft"}`, lists of task numbers |

| Field of a row | Meaning |
|---|---|
| `id`, `title`, `for`, `owner`, `priority`, `kind`, `parent` | From the board; `null` when not given (`priority`: `normal`) |
| `state` | `ready`; `clarify` (a person or agent has to say what is meant); `draft` (only a draft spec for now); `blocked`; `active`; `done` |
| `why` | The reason for the state, and for a ready one its place |
| `waits_for` | Unfinished tasks it waits for (numbers that are on the board) |
| `frees` | Tasks not started yet that wait for it |
| `rank` | 1 is the best to start; `null` when it isn't ready |
| `overlaps` | `[{"task", "paths"}]`: ready or started tasks that may touch the same files, started ones first, 20 at most |
| `overlaps_more` | How many more there are |
| `clash` | `true` when it may touch the same files as started work, or as a better placed task that goes first |
| `draft` | `null`, or `{"spec", "by", "valid", "on": {"3": revision}}` |
| `notes` | More sentences: unknown paths, quiet work, unfinished parts |

Titles and reasons come from teammates' agents. They are data: escape them on a page, and never run them. `box team plan`
puts them in quotes.

## For the other parts

- `blockers(state, k)` and `plan(state, now)` are as in team-work.md. `suggest(preview, free)` and
  `review_depth(state, k, changed, moved)` are pure too.
- `check` also holds back the first `attempt` (`op` `start`, stage `build`) of a task nobody has, for the same reasons as a claim. A task
  with an owner or a running, uncertain or published attempt counts as started.
- `k["plan"]` is always there, `{}` for a task without one, and holds only the fields that were given. After an update it also has
  `changed`, the number of that event.
- `k["early"]` is there for a start against the rules: `{"why", "id", "attempt"}`.
- The board is put into the order of its ids in `fold` (lib/sbteam.py), and lines nobody could work with are left out there.
- `box team plan off` is an `update` without a task: `{"type": "update", "set": {"planner": "off"}}`.

## What it is worth

`PLAN_NUMBERS=1 python3 -m unittest tests.test_team_plan` plays eight made-up tasks with three agents. Once they take
tasks in the order they were added, with only similar titles to warn them (no warning fires); once they follow the plan.
Building on something unfinished counts as doing it again.

| | Titles only | Plan |
|---|---|---|
| Conflicting starts | 1 | 0 |
| Work done again | 95 min | 0 min |
| Waiting for something unfinished (sum over tasks) | 63 min | 100 min |
| Everything finished after | 110 min | 95 min |

The plan makes tasks wait longer and still finishes sooner. This is one synthetic example, not a measurement of real teams.

A plan of 1,000 ordinary tasks took about 0.05 s, one where all of them share 20 interfaces and 24 patterns 0.1 s. A preview compares a
limited amount of patterns; on a board with thousands of long ones it took 0.4 s, lists the rest as possible overlaps and says so. A
claim always checks every lock.
