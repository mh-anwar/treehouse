# One T3 entry point across linked machines

A person can work from one T3 while treehouse distributes new agent sessions. The T3 behind that entry point
is the hub. Each linked worker still needs its T3 environment for remote sessions, with its own project folders
and sign-ins. A sleeping worker can wake through its T3 socket. Keep those environments available when
consolidating the public entry point. Stopping them removes the destinations the hub can use.

## What the hub can dispatch today

- `box balance` shows how recent starts were placed and why a machine was skipped. `box pick` shows capacity
  and T3 links. It has no particular task, so it cannot promise that a model or project will run there.
- The placement hook checks new T3 threads and delegates. It respects a chosen destination. Work tied to the
  current checkout, a local file or a running service stays there. A portable delegate gets its own checkout
  and instructions for using the chosen commit. The hook cannot move a subagent inside an existing process.
- A worker reports stored sign-ins separately from T3's last check. The hub uses T3's advertised model names
  and aliases, and rejects failed sign-ins, stale checks, known refusals, changed environment identities and
  incompatible billing. A model missing from an incomplete list is unconfirmed. No paid request is made to
  probe a model. The provider check can be up to six hours old, and worker information is refreshed in the
  background after ten minutes. A newly woken worker may miss the first start while it refreshes.
- An older worker without provider checks can take an inherited session during an upgrade. A request naming
  a model needs a worker that confirms it. A new installation with no links continues locally. These checks
  also apply when a new machine joins and publishes its first report. There is no new setting.
- A retry after a model refusal visible in a Claude Code tool result avoids that worker's affected model for
  ten minutes. Other models remain eligible. When the hub has routed a request with a client request ID,
  it holds attempts to route that ID again from the same session for 30 minutes. Check the original task
  before retrying. The hook does not know what happened inside an unreachable worker.

## Updates from a delegate

The parent can ask a running delegate a question through the existing T3 link with `t3_thread_send` and the
environment and child thread from the start. That link may work in only one direction. To send progress back,
ask the delegate to “send progress to me with `t3_thread_send`”. Placement adds private `box t3 tell`
instructions when the worker confirms it can reach the parent. The instructions also work for a machine
chosen explicitly when the hook can verify the link and rewrite the task without granting permission.
The choice of machine always stands.

Automatic placement keeps tasks naming `t3_thread_send` here when the recipient is unclear, another thread
is named, or the parent cannot create a return address. Older workers can still take other tasks. A new
machine qualifies after the account link is confirmed and placement refreshes its worker information.
No extra port, service or setup is needed.

Use a file tool to write the address on the first line of a private temporary file and the update on the
following lines. Follow the instructions in the task to send it on standard input and remove the file.
Shell commands can appear in process listings, so keep both the address and update out of them.
Each update can have up to 2,000 characters. Text that looks like a credential is masked.

The worker sends the update through the confirmed SSH connection as the same account. The parent checks the
worker address and looks up its own T3 data directory and thread from a random key valid for six hours.
Each start allows six updates per minute and 60 in all. Each parent thread allows 12 updates per minute
across all its delegates. The private record in `~/.sharedbox/tell` keeps hashes of the key and updates.
Starts clear expired records after the last minute of updates has aged out.

T3 gets quoted delegate text on standard input to `t3 thread send`. A busy thread queues it for the next
turn. A finished or settled thread gets a new turn. Deleted and archived threads get nothing. The command
checks for pending questions and approvals before sending because T3 can take a message as an answer.
A question that appears between that check and delivery can still race the send.

Retry with identical text. The parent records each update before calling T3. If the connection drops,
a retry returns the recorded result. A sleeping or missing T3, a T3 version mismatch or a pending question
allows another attempt later without using the quota. If T3 might already have accepted the update, the record
stays uncertain and the command will not send it twice. Put any unconfirmed update in the normal final answer.

## What takeover still needs

The [Successor rule](successor.md) concerns the main role. Moving a website or a bot does not recover a T3
database, an unpublished commit or a command already running on a worker. The following are acceptance
conditions for unattended hub recovery.

1. Keep a verified standby copy of the hub's T3 state and required project data. Copy a consistent SQLite
   snapshot, including committed changes in the write-ahead log. Record the age of the last verified copy.
   A missing drive or empty snapshot must never replace a known good copy.
2. Before making the standby writable, obtain exclusive authority and prevent the old hub from serving writes.
   If that cannot be established, keep existing workers alive and report the uncertainty through an independent
   channel. A returning hub must first learn the current authority and reconcile its data.
3. Persist each dispatch before sending it, including the attempt ID, commit, worker, owning session and result.
   Ask the original worker for that ID after a lost reply. Continue an existing run when possible. Start a
   replacement only after confirming that the previous one cannot still publish work. Keep one completion
   record across provider resets and hub changes.
4. Test losing a worker before and after acknowledgement, losing the hub during a write, an inaccessible
   witness, a stale standby and a returning former hub. Verify that the original chat remains accessible,
   no work starts twice, and personal projects stay within their account.
