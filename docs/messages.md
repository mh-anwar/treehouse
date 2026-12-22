# What treehouse can send the owner

With `PROBLEM_AGENT=on` (`box problems on`, `box help problems`). The aim: a normal month has no message at all. Agents
start by themselves; the owner hears only what nobody else can decide or do. A message says in everyday words what
happened, what they have to do, and one step. It never has a command, a file name or an error text in it.

## Really the owner

| When | Example |
|---|---|
| The main machine is off for 40 minutes | "birchbox went off at 14:02 and didn't come back by itself. Press its power button, and check that its power and network cables are in." |
| Another machine is off for 2 hours, and an agent couldn't bring it back | The same |
| An agent looked into a problem and only a person can decide: a new disk, money, who may get in, deleting something. Once a month per problem at most | "The disk in oakbox is failing. It needs a new one, about 60 dollars. Tell any agent: order it." |
| A request that costs money, gives a friend access, deletes something or is a real risk. Asked once; unanswered for 14 days it closes | "bob asks for something: he wants a paid tool, 5 dollars a month. Tell any agent: yes or no to bob's request." |
| An emergency that is still there 12 hours after it began, and no agent asked about it: a full or failing disk, no backup for a day, a failed test restore, a hole being attacked, the public site's free places used up. Once a week while it lasts | "oakbox is almost out of disk space. An agent couldn't free enough by itself. Tell any agent: show me what takes the most space on oakbox. Then say what may go." |
| A machine has the same start-up trouble for more than 3 days in a row | "oakbox may not start again after its next restart. Agents tried for 3 days and couldn't fix it. Tell any agent: what does oakbox need from me?" |

When the main machine is dead and a standby is chosen (`box problems standby NAME`), the first and the emergency ones go
to the phone from there, once per outage.

## An agent

| What | Which agent |
|---|---|
| Security findings, one problem per cause, whatever the count | A thread of its own (`lib/sbproblems.py`) |
| A failed service, one of the owner's servers that keeps failing, updates that fail, coding agents that don't update, critical holes an update closes, a disk getting full, three restarts by itself in 14 days, three alike `box issue` notes in 14 days | The same |
| The emergencies above, in the first 12 hours | The same, first in line |
| A machine that started in a fallback mode, wouldn't start again, held its restart, or has a broken recovery path; another machine that is off, in the first 2 hours | The "Machine trouble" thread |
| Crashes in treehouse itself | The "Crashes on ..." thread |
| Every `box request` | The request agent decides: installs it, finds another way, or says what the asker can do. What didn't work is tried again after 1, 6 and 24 hours |

## Silent

The weekly report, the daily digest, "restarted by itself", "is back", an update that was rolled back, what the request
agent did, machines repairing each other over recovery SSH, a friend's stopped server (their own page shows it). All of
it is on the dashboard, in `box problems` or in the logs. Messages about something that is over are marked done.

## Only when asked for

The test alert, the test email, the Telegram test, and the note a machine sends while it is being moved to NixOS.
Messages from other people (`box msg`) aren't treehouse's own. Friends get one email before a project of theirs is
archived.
