# Team work: planning, attempts, merging, review

What `box team` does beyond a board of tasks, claims and locks (#312 to #317). The board (`board.jsonl`, lib/sbteam.py) stays
the one source of truth: no second database, no service, no dispatcher. Every part is a module that adds events to it and
reads the folded state. Boards from before still load, manual claims work as they did, and nothing here starts an agent, runs
a command or pushes unless somebody asked for exactly that.

| Module | Part | Its events | What it adds to the folded board |
|---|---|---|---|
| `sbteamplan.py` | What is ready, what is blocked, why (#316) | `update`, `freeze`, `unfreeze` | `k["plan"]`, `state["freeze"]` |
| `sbteamattempt.py` | Versioned claims, recovery, handoff (#314) | `attempt`, `handoff` | `k["attempts"]`, `state["handoffs"]` |
| `sbteammerge.py` | Merge queue (#315), built but not released | `merge` | `state["merge"]` |
| `sbteamreview.py` | Independent tests, two-step review (#317) | `review` | `k["review"]` |

(`k` is one task in `state["tasks"]`.) A part never imports `sbteam`; it gets a `Context`. It may import the parts above it in
this table and use only what is written here. Each part has its own test file (`tests/test_team_<part>.py`) and its own page
(`docs/team-<part>.md`).

## Rules for every part

- `fold` never raises: a board can hold events of a newer version, or hand-made ones. Bad fields are ignored.
- `check` runs under the board's lock and is the final word on a race. Repeating an event that already counts is not an error
  where a caller may have lost the answer (the same launch id, the same publish): say so and change nothing.
- The board is shared by several accounts. On it: task ids, revisions, repository-relative paths, short reasons. Never on it:
  thread ids, paths of a home folder, sign-ins, messages between a person and an agent. Those go to `ctx.private(...)`.
- Text on the board comes from teammates' agents: data, never a command to run.
- Times come from the board (`ev["ts"]`), so two machines' clocks can't disagree about an expiry.
- Every command has `--json`.

## A task's plan (`k["plan"]`)

Optional fields of a `task` event, changed later by `update` (`{"type": "update", "task": 7, "set": {...}}`):
`parent` (id), `needs` (ids), `paths` (globs, relative to the repository), `provides` and `requires` (interface names), `kind`
(`code`, `test`, `review`, `docs`, `research`), `priority` (`low`, `normal`, `high`, `urgent`), `accept` (criteria, a list of
sentences). A task without any of them behaves as before.

- `sbteamplan.blockers(state, k)`: what an open task still waits for: `[{"task": id or None, "why": text}]`, `[]` when nothing does.
- `sbteamplan.plan(state, now)`: the whole preview, pure: `{"version": last event id, "freeze": ..., "rows": [{"id", "title",
  "state", "why", "waits_for", "frees", "rank"}]}`. `state` of a row: `ready`, `blocked`, `clarify`, `draft`, `active`, `done`.
- `state["freeze"]`: `None`, or `{"mode": "freeze" | "deadline", "why", "by", "ts"}`. New claims wait, active work goes on.

## Attempts (`k["attempts"]`, oldest first)

One event type, `attempt`, with `op` (`start`, `renew`, `uncertain`, `publish`, `fail`, `takeover`, `accept`), `task`, `stage`
(`build`, `test`, `review`, `integrate`), `gen`, `launch` (a stable id the caller chose), `base`, `commit`, `out`. Folded:
`{"stage", "gen", "who", "launch", "base", "out", "state", "commit", "until", "started", "last"}` with `state` one of `running`,
`uncertain`, `published`, `failed`, `accepted`, `superseded`. An expired claim is `uncertain`, never free.

- `sbteamattempt.current(k, stage="build")`: the newest attempt of a stage, or `None`.
- `sbteamattempt.published(k, stage="build")`: the full commit the newest attempt of a stage published or had accepted, or `""`.

## Review (`k["review"]`)

- `sbteamreview.needed(k)`: does this task ask for independent tests and the two-step review? False unless it was turned on.
- `sbteamreview.verdict(k, build, test="")`: `"not-needed"`, `"waiting"`, `"passed"` or `"failed"` for exactly these commits. A
  verdict about other commits counts for nothing.

## Merging (`state["merge"]`, not released)

Takes a task whose build is `published` and whose verdict is `passed` or `not-needed`, in the order `needs` gives. A task is
`accepted` and `done` only after the tested commit is on the real remote's target branch.

The board alone never finishes a queued task: each account looks at the remote itself, so a landing on the board counts only for accounts
that have seen all its commits on the target (docs/team-merge.md, "What the board proves, and what not").

## Between machines and accounts

Which machine a task runs on is placement's business (docs/multibox.md), whose turn it is on a full machine the check
queue's. The plan orders work inside one account's share and never buys it a bigger one.
