# Repeated checks: what was measured, and why results aren't reused

When one job is split over several agents, each tends to run the whole test suite. Two ideas to save that work were
measured on the history of agent sessions on several linked machines: 8 weeks, 180,000 shell commands, 17,566 checks
(test runs, type checks, lints, builds), 121 hours of them. Times include waiting in the check queue and, for background
runs, the time until the agent was told.

## Handing back an earlier result: not built

**Don't build this again without new numbers.** It would need a new measurement in which identical checks repeat far more
often than below, and a way to show that the kinds of checks it covers never change their answer on the same files.

The idea: a check that passed on exactly the same files isn't run again; the agent gets the earlier output.

| | |
|---|---|
| Same command in the same folder, passed before, and the log shows no change to a file since | 640 runs, 3.7 hours: 3 % of the time. This is close to the most that could be saved |
| Of those, runs that failed the second time | 94 (15 %). Something changed that the log doesn't show, or the result isn't stable |
| Type checks and lints only (nothing but files decides their result) | 113 runs, 0.8 hours in 8 weeks |
| Same suite with the same test counts in another worktree within 6 hours | 12 of the 721 suite runs whose counts could be read |
| Whole suites run by helper agents after something in their session may have changed files | 1,121 of 1,148 |

- **It isn't the same code.** Helpers repeat the same command on their own, different changes, so there is no earlier
  result to hand back.
- **It isn't safe for tests.** Whether a test reads the clock, the network, a database or a random number can't be seen
  from outside, and 15 % of the repeats show that it matters.
- **It costs what it saves for the rest.** Being sure means looking at every file the check could read, ignored ones and
  dependencies included, for each check: 0.02 to 2 s in the projects measured, plus 1 to 39 s to read them once in each
  new worktree. Over all type checks and lints that is, by a rough estimate, about the 0.8 hours it could save.

A silent mode that only records would have cost the same on each check, for a saving already known to be this small.

This is a replay of what agents ran, not of what was in their folders: a change made outside an agent's log isn't seen
(the saving is then smaller), and an unneeded `git pull` counts as a change (then larger).

## A reminder for helper agents: built (`lib/sbsuite.py`)

385 helper sessions started a whole suite 1,148 times, 13.2 hours. 739 of these runs, 7.2 hours, were by
Claude Code helpers that had already started one in the same session: the most a reminder at the first one can save. The code isn't combined yet, so those runs prove little that the
helper's own tests don't.

- **What the agent sees**: one line next to the result of the command, once per session. It goes through Claude Code's
  hook, not through the command: stdout, stderr, exit code and timing are the command's own. The hook gives no
  decision, so permissions are asked as always.
- **Who gets it**: Claude Code subagents (the hook's `agent_id`), and T3 delegates running Claude Code (a thread id that
  starts with `thread:delegated-task:`, or `delegatedFrom` in T3's record of a thread started from another machine).
  Threads opened as work of their own get nothing. Codex gets nothing: helpers there started 15 whole suites in all, and a
  line on stderr could end up in a program that reads it.
- **What a whole suite is**: a known test command in which every word is known to select nothing. Anything else is
  silence. In the replay it matched 1,005 commands of 357 helper sessions, each of them a whole suite.
- **Cost**: 0.5 ms more for each shell command (17.7 to 18.2 ms), 2.6 ms more when a helper starts a suite, and under 4 ms
  on top when T3's database has to be asked.
- **Off**: `box suite-note off`, `box suite-note off --project`, `TREEHOUSE_SUITE_NOTE=off CMD`.
