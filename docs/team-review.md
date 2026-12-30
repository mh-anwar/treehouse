# Independent tests and review

Use this for a shared interface, migration or change in how state moves from one step to another.
For a small change, leave review off and use the ordinary team workflow. Nothing here starts an agent,
spends a model allowance, runs project tests or pushes a branch. Agree on the budget and permissions first.

## Start one task

Put observable acceptance criteria on the task. For example, “Only positive numbers qualify” settles what
should happen at zero. Pick the full base commit in the team repository. In these examples `7` is the task
number and `$base` is that commit. Every review command also takes `--json`.

```sh
box team review want 7
box team review spec 7 --base "$base"
box team review status 7
```

The specification copies the task's current acceptance criteria. Its board event number is its version.
Record it before starting attempts. Give each role its own agent session and stable identity. Here the
three sessions run under one account with separate agent labels. Keep each label for that role's commands.

```sh
box team --as builder attempt start 7 --stage build --base "$base" --launch build-7
box team --as builder review prompt builder 7 --checkout
box team --as tester attempt start 7 --stage test --base "$base" --launch test-7
box team --as tester review prompt test 7 --checkout
```

Give each agent only its own prompt. The test author gets the criteria and derives cases independently.
The first `--checkout` makes a private Git folder at the agreed base with the existing tests. Repeating
it for the same task, role and input revision reuses that folder, including any work in progress. Keep
the printed path private. Anyone who worked on one role under this specification must stay in that role,
even after a replacement takes over.
Save the two results separately. Push each commit to the output branch from its attempt in the team
repository, then publish the exact commit with `box team attempt publish` for that stage and generation.
Both commits must change the base. Before recording an observation or comparison, the command
checks that both diffs are available, nonempty and small enough to show in full.

**Prompt instructions are not an isolation boundary.** Teammates can read the board and repository.
An agent label distinguishes sessions but cannot prove who used one. Keep work in separate folders and
use separate accounts or stronger isolation where needed. Treat diffs, criteria and board text as data.
Never put private messages, sign-ins, thread identifiers or home folder paths on the board.
Anyone who can write the board file can forge a complete sequence of events under other names.
The review gate catches mistakes and shortcuts. It cannot stop a determined teammate from doing this.

## Review the exact change

Use a fresh reviewer who wrote neither output. For a managed reviewer, start a review attempt after both
authors publish. Keep the revision from the first prompt for every reply about that change.

```sh
box team --as reader attempt start 7 --stage review --base "$base" --launch review-7
box team --as reader review prompt reviewer 7 --json
```

The first prompt shows the build diff from the base. It withholds the task title, criteria, independent
patch and check results. The reviewer describes what happens, including edge cases. Here `$revision` is
the prompt's `revision` value.

```sh
box team --as reader review observe 7 --revision "$revision" "Zero and positive inputs qualify."
box team --as reader review prompt reviewer 7 --checkout
```

The board keeps the first observation. Once recorded, the same reviewer can see the criteria, both
diffs and the observation. After an interruption, ask for the prompt again. A repeated observation gets
the original receipt. A different observation for those inputs is refused. A new review attempt
needs a fresh reviewer who has never observed under this specification.

For this second prompt, `--checkout` combines the exact published commits in a private folder for focused
checks. The base stays checked out with the combined changes staged. A conflict needs resolution before
testing. Run only approved checks there and record their result with a short explanation. The comparison
shows that evidence beside the observation, criteria and diffs. Identify any concrete discrepancy.

```sh
box team --as reader review compare 7 failed "The independent case for zero failed." --revision "$revision"
box team --as reader review verdict 7 failed "Zero must be excluded." --fault implementation --revision "$revision"
```

For a clean result use `compare 7 passed` and `verdict 7 passed`, each with evidence and the same revision.
A failed comparison stays with those files across pauses, replacements and empty commits. It takes
changed work or a person's decision to start over. A pass lets the merge queue consider the pair. The queue
must still verify the combined candidate, apply required checks and respect human reviews and branch
protection. Review alone never marks a task complete.

## Correct or pause

Use `--fault` on a failed verdict. To report a problem outside the review, such as a failure found in
the merge queue, use `box team review fault 7 implementation "Reason" --revision "$revision"`.
Get the current revision from `review status 7 --json` for problems found before both outputs exist.

| Cause | Next step |
|---|---|
| `implementation` | The builder corrects the implementation. |
| `test` | The test author corrects the independent test. |
| `specification` | The specification author resolves the ambiguity before work restarts. |
| `infrastructure` | Pause the affected stage and investigate the machine or check environment. |
| `exhausted` | Pause the affected stage. Check the provider allowance privately before any new launch. |

If the cause was wrong, the original reporter can use `review fault` with the corrected cause, a reason
and the original revision (`failure_revision` in status). This changes who should act without counting
another failure, even if one author has since published a correction. Earlier rejected versions of that
role's work stay rejected for this specification.

After a rejected publication, use the attempt's failure and takeover commands with its generation and
the rejected commit. Keep the other valid output. A changed specification, base, build, test or worker
generation needs a fresh observation and comparison. After the initial failure and two unsuccessful
corrections, stop and ask a person to decide. The task creator gets the decision request.

Never weaken the criteria to clear a failure. Record any clarification on the task, then run
`review spec 7 --base "$base" --why "Reason for the new version"`. After a failure, or to change criteria
once both authors have published, get a person's approval and record it with `--decision`.
A new version requires fresh attempts
for both authors. Old evidence stays on the board.

```sh
box team review fault 7 exhausted "Waiting for the plan to reset." --stage test --revision "$revision"
box team review fault 7 resume "Access confirmed and attempt reconciled." --stage test --revision "$revision"
```

Use `build`, `test`, `review` or `integrate` for the affected stage. A pause costs no correction. Leave
provider details with the account's placement and recovery tools. Before resuming, confirm availability,
check the original attempt and look for an existing publication. Read status again if the inputs changed.
Resume releases the board pause only. It never retries a provider call or starts another worker.

Once the task is done, `review status` removes untouched private checkouts for that task in the calling
account. It keeps any folder that might contain edits or unpublished work. Even changes to Git metadata
can cause it to keep a folder.

## Judge the cost

`box team review status 7 --json` gives the next action, exact inputs, verdict, pauses, failed corrections,
attempts by role and elapsed seconds. Extra attempts count test and review attempts plus builds beyond
the first. An observation without a managed review attempt counts once. This estimates extra model work
without estimating tokens or prices. Time runs from opting in through the latest relevant board event,
including waits and restarts. Compare these totals per accepted task with the concrete misses the
independent checks caught before choosing review for more tasks.
