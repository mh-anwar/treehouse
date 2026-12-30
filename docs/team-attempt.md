# Interrupted team work

Use `box team recover --json` after a lost connection or a coordinator restart.
It reads the board and the team repository. It never starts a worker, sends a
message, pushes a branch or changes the board. The foreman can point out a
quiet task but cannot give it to another worker.

## Start and renew

A manual task can still use `box team claim`, `progress`, `release` and
`done`. For a worker that may need replacing, record an attempt **before**
asking it to start. For example, in the team clone, use the agreed base commit.

```sh
base=$(git rev-parse HEAD)
box team --as lead attempt start 7 --launch page-1 --base "$base" --worker alice/page --json
box team --as lead attempt start 7 --stage test --launch cases-1 --base "$base" --worker bob/cases --json
```

Each stage has its own generation, starting at 1. The stages are `build`
(the default), `test`, `review` and `integrate`. Their roles are builder,
tester, reviewer and integrator. The last two stages record the exact build
and test revisions and generations. Start them after the outputs are
published. The planner checks dependencies before work starts.

Use one public launch id per request across the team. Retry a lost answer
with the same id, account, worker and base. A repeat returns the existing
attempt with `replayed` set to true, even after it has ended. Do not start
another worker for a replay. Never use a thread id, password or other
private value as a launch id or label.

The output is a new branch in the team repository. By default the first
build above uses `team/7/build/1`. To choose another, give a relative branch
name with `--out`. Each generation needs an unused branch separate from
the default branch. A previous manual claimant can start a worker and
keep ownership. Progress, tests and review do not transfer the task.
Once a build has an attempt, use its generation for updates. A plain `done`, `release` or forced claim cannot
bypass it.

```sh
box team --as page attempt renew 7 --gen 1 --ttl 900
box team --as page attempt show 7 --json
```

The default lease is 900 seconds. Give a duration of 1 to 86400 seconds.
The machine writing the board sets the time. Only the worker account can
renew, including from a new agent session. Record a known commit with
`renew --commit` before pushing so the coordinator can find it even if
the branch moves. After the authorized push
to the team repository, report the full commit id.

```sh
box team --as page attempt publish 7 --gen 1 --commit "$(git rev-parse HEAD)" --json
```

Publication requires a reachable commit. The output branch tip takes
precedence over an earlier checkpoint. A build still at its base has no
result. If the branch holds a different commit, push the intended commit
and try again, or publish the commit already there. Once published, that
revision stays fixed. If more commits follow it, recovery points out the
newer work and keeps the original revision for verification.

## Finish without the merge queue

The task creator, owner or coordinator account can close a managed task
with its current build generation. For work in the merge queue, let the
queue finish it or withdraw it first. Any required independent tests and
review must pass before either command can close the task.

After integration, use `finish`. It checks that the target branch contains
the published build commit, even if other changes have landed since.
By default it checks the team repository's default branch. Use `--target`
to name another target. The worker's output branch cannot be the target.

```sh
box team attempt finish 7 --gen 1 --target main
```

For a project hosted elsewhere, give `--repo` a checkout or remote address.
For example, from a project checkout, use
`box team attempt finish 7 --gen 1 --repo . --target main`.
This checks the checkout's origin. Local commits alone do not count.
The command fetches into a private copy and never pushes. The board records
the branch and revisions without the checkout path or remote address.

If the task needs no change, cancel it with a short public reason.

```sh
box team attempt cancel 7 --gen 1 --reason "Already covered by another change."
```

Both commands check the generation under the board lock and let dependent
tasks continue. Cancellation records the reason without accepting a commit.

## Decide what to resume

| Recovery status | Next step |
| --- | --- |
| waiting | Check the existing worker by launch id. Let it continue or renew. |
| uncertain | Check the worker and team repository. A missed update, lost connection or unreadable repository leaves the claim in place. |
| verify | Inspect the exact commit. Continue with verification, keeping the existing generation. |
| retryable | A failure was confirmed. Check again before replacing the worker. |

A worker can report its own failure with `attempt fail 7 --gen 1`. To mark
a lost connection, use `attempt uncertain 7 --gen 1`. To record a failed
verification of a published result, give its exact `--commit` with `fail`.
A coordinator can do this without declaring that the worker crashed.

The accounts of the task creator, owner, coordinator and current worker
can explicitly take over. A new thread on the same account keeps this
authority. A takeover clears a block on the task. To clear a block without
replacing a worker, use `box team handoff unblock 7`.

The creator, owner or current coordinator can transfer coordination for
this task with `box team handoff transfer 7 --recipient ada`. This gives
that account recovery and transfer rights. The creator and owner retain
their rights. Pending decisions keep their original recipients.

Check the child in the tool that started it. Supply `--child not-started`
or `--child failed` only after confirming that outcome. If the board already
records failure, the extra confirmation is optional.

```sh
box team --as lead attempt takeover 7 --gen 1 --launch page-2 --child failed --worker ada/page --json
```

Here `--gen` is the generation to replace. Supply `--commit` if the child
reported a revision just before contact was lost. Under the board lock,
takeover checks the old branch and known revisions again. A published result
goes back to verification. Otherwise a confirmed failure can advance to
generation 2. Inspect the returned generation and state before launching.
No automatic takeover runs. A late commit stays with its old generation
in `attempt show 7 --json` under `late`. It cannot finish the replacement.
Recovery lists conflicting reports and pushes to older branches for
inspection. Under `conflicts`, look for manual claims and completion
reports from older clients that could not advance managed work.

After an interrupted review, run `box team review status 7 --json` and
resume the indicated step. Reuse an observation only for matching inputs.
If the inputs changed, use `attempt takeover` with a fresh reviewer and
a new launch id, even if the old review was published or accepted.
After a lost acknowledgement of integration, check the merge queue and the real target before trying
again. A branch in the team repository alone cannot prove integration.

## Leave a handoff

```sh
box team handoff save --next verify --json
box team handoff show --json
```

Choose `check`, `verify`, `dispatch`, `decide` or `wait`. Only the action is
saved. The latest summary is rebuilt from the board at that point. It
includes outstanding task numbers, remaining dependencies, stage revisions
and unresolved decisions. Compare it with the current summary and run
`recover` again before dispatch. Keep conversations, local paths and
credentials off the board.

## Collect a decision

Use a positive decision number. A decision belongs to the participant who
asked, keyed by task, role, generation and decision number. For example,
the worker asks, another participant records an outcome and the original
worker collects it. A participant is an account and label together. The
same account can use different labels for the worker and the person
answering. The original asker and the current recipient cannot answer.

```sh
box team --as page handoff ask 7 --gen 1 --decision 3
box team --as lead handoff reply 7 --gen 1 --decision 3 --answer approved
box team --as page handoff receive 7 --gen 1 --decision 3
```

Only the coordination outcome (`approved`, `declined`, `revise` or `pause`)
belongs on the shared board. Keep the discussion in the private thread.
Use the original `--stage` on all three commands for other stages. Repeating
an answer does not queue a second delivery. The recipient can repeat
`receive` to read the same answer and who gave it, even after a lost reply.

Collection is explicit. A T3 request keeps its thread id in the asking
account's private team folder. Return to that thread on the same machine
to collect. Outside T3 use a distinct participant label. A missing recipient
leaves the answer pending, even after a takeover. There is no fallback to a
default inbox or another linked session. Only the recipient can transfer
the decision explicitly, for example with
`box team --as page handoff redirect 7 --gen 1 --decision 3 --recipient ada/page`.
The named participant can then collect it with the original decision key.

Existing boards need no conversion. A new team or a teammate joining later
reads the same events. A teammate needs their own participant label and
access to the team repository. No new service or sign-in is required.
