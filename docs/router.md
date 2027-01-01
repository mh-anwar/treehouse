# Usage-aware subscription router and thread successor

treehouse can spread new agent sessions across your AI subscriptions and rescue threads whose subscription hits a
long limit or stops working. Both parts are **off by default** and use only each provider's own official app and
sign-in (treehouse never ships, installs or configures a credential proxy, and never runs headless `claude -p`).

## Billing safety (subscriptions only)

Automatic routing and thread failover only use verified flat-rate subscription sign-ins:

- Each T3 provider instance is classified as `subscription` (OAuth login files), `proxy` (custom `*_BASE_URL`),
  `api_key` (direct `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CODEX_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`,
  or Codex `auth.json` in API-key mode), or `unknown`.
- Pay-per-token `api_key` instances are **excluded from automatic routing and failover**, even when every
  subscription is low. They will never be billed accidentally.
- Direct `subscription` instances are slightly preferred over opaque `proxy` endpoints so native provider prompt
  caches stay intact.

## How it chooses a subscription (`lib/sbrouter.py`)

For each known quota window `w` (such as a 5-hour or weekly window) on a subscription `s`:

```text
lasts(s, w) = left_w * size_w / (max(measured_burn, agents * a) + recent_starts * a + weight * a)
fits(s)     = for every known window w:
                lasts(s, w) >= min(time_until_reset_w, 2 h)
                and left_w * size_w >= first_request_allowance
                and (w != 5h or left_w >= 15%)
score(s)    = lasts(s, longest_window) / max(time_until_reset_longest, 1 h)
              * preference * short_taper(5h) * proxy_factor
```

- **5-hour window protection.** Below 30% remaining on a 5-hour window, a subscription's score tapers smoothly so
  work shifts to healthier accounts before hitting the 5-hour wall; below 15% it is demoted behind healthy accounts.
- **Refusals override percentages.** A subscription answering `429` gets growing pauses (`15 -> 30 -> 60 min` after
  3 refusals in 15 min); `402` or a weekly `429` marks it `out` until its reset; `401` or `403` ("plan ended" /
  "payment past due") marks it `dead`. Refusals are scoped by model, account, or organisation.
- **No silent refusal.** If every flat-rate subscription is low, the router picks the non-refused one whose
  shortest window lasts longest and logs a warning (still never falling back to a pay-per-token API key).
- **Named models are respected.** At launch, a model the caller named is never substituted; only the sign-in
  instance (of the same provider) may change.
- **A plan is used for its own company's models only.** The Antigravity plan also offers Claude and GPT models, from a
  small separate quota. The router never picks them, at a start or when it rescues a thread: that work goes to a Claude
  or ChatGPT sign-in. A person can still choose one by hand in T3.
- **Multiple sign-ins of one provider.** Each T3 provider instance uses its own profile folder (`homePath` /
  `CLAUDE_CONFIG_DIR` / `CODEX_HOME`). The `claude` launcher skips the shared token file whenever
  `CLAUDE_CONFIG_DIR` points at a separate profile folder, and `ready_logins` checks each instance's own folder.

## Thread successor (`lib/sbroutermoves.py`)

A background tick scans T3's read-only database for threads whose latest run failed:

- **Short limits (< 20 min)** are left to T3's built-in retry so the existing prompt cache is preserved instead of
  throwing away cached context. An expired reset never starts a new hold or an automatic handoff.
  Without a reset time, the one-hour estimate starts when the request failed, even if the first scan is later.
- **Long limits (>= 20 min)** wait 2 minutes, then report (default) or continue on another flat-rate subscription
  when `box router successor on` is enabled. Behind a proxy, the model can select one account. The router records
  a quota refusal against that model on this machine and linked machines. On upgrade the next pass narrows an
  older refusal when it can match it to the failed run. The reset time stays the same.
- **Dead accounts (401/402/403 plan ended)** mark the subscription dead and report or continue right away.
- **Lean `/pickup` handoff by default (no context dump).** When continuing automatically or via
  `box router continue THREAD`, treehouse starts a fresh thread (`t3 thread start`) with a compact `/pickup` brief
  naming the failed thread ID and checkout/worktree path. The new agent checks `git status` first and reads only
  the open user requests via `t3_thread_read` on demand, rather than dumping a huge old context onto the new
  account and burning through its quota.
- **Optional same-thread switch (`--mode same-thread` / `--same-thread`).** Switches the existing thread via
  `t3 thread configure` (using T3's built-in bounded summary) and sends one guarded message; queued, held, running,
  or approval-waiting threads never receive an automatic message (at most their provider is switched and the user
  is told).
- **Safety checks:** live delegates in the same checkout pause continuation until they finish; a durable `fsync`
  journal (`~/.sharedbox/router-moves.jsonl`) and a unique marker checked across all threads prevent duplicate
  pickup threads or duplicate sends after a timeout or crash; a thread chain moves at most 3 times in 24 hours.

## Work that waits for a usage limit (`lib/sbpause.py`)

Works with the router off too. T3's database is only read, and the one thing done to T3 is `t3 thread settle`, which switches a
planned restart off. A wrong call-off is far worse than a missed one, and the rules follow from that.

- **What is used up.** Every run that ended on a usage limit in the last 8 days, until its reset time. For a direct sign-in the
  whole account; only the refused model behind a proxy (the model decides which account is asked), when the message names a model, or
  when another model worked on that sign-in since. The start notice and `box paused` use the same scope.
  A sibling's start leaves the pinned model's wait intact. A later turn of the same model that worked ends it. A usage reading counts from
  the moment it was taken, and a turn that worked after it beats it. A limit belongs to the account it happened on: when a
  sign-in changes hands, what was known about it ends, and one from before treehouse knew the account is reported without its hash.
  A limit in the minutes between the change and the next look is missed. Kept in `~/.sharedbox/pauses.json` (0600).
- **The same account on several machines.** `export()` gives hashes of the sign-in, account and model, and times, for `_route-info`
  (`"paused"`). No label, model name, thread, title, address or message leaves the machine.
- **Restarts.** treehouse calls one off by itself only with proof: the parent's own `task_cancel` of exactly this delegate (any task id
  of its chain of retries), answered by T3, after it stopped; or `hand_over()` for exactly this run. And only a restart whose request id
  says that T3 made it by itself. The same task text, a similar title, an archived, deleted or settled parent and a thread that
  treehouse moved are shown with the command, never acted on.
- **T3's own view of a thread.** Its latest run is the one that ended last; waiting turns, and cancelled ones that never started, don't
  count. A waiting message is looked at apart: somebody still wants that work, so it isn't called off. T3 restarts a run only while the
  thread is on the provider it failed on.
- **Bound to what was decided.** Run, restart request, proof, open questions and waiting messages are read again right before the
  settle, also on another machine, which gets the run and the request over SSH, for `box paused cancel` as well. Whatever changed:
  nothing is done.
- **No undo.** The thread is read once more after the settle. If something newer came in between, `box paused` reports it and treehouse
  leaves the thread as it is: whether somebody wants the work to run or to stop can't be known. A message there starts it again.
- **No resume.** treehouse never goes on with stopped work. T3 does where its setting for it is on, or where somebody asked for it in the
  thread; otherwise a message in the thread does. `box paused` says which of the two it is.
- **Couldn't look isn't "nothing there".** A locked or damaged database, or another version of T3, changes nothing that was known, and
  another machine that can't look counts as one that didn't answer.
- **The pass** runs every 10 minutes, reads everything once and starts nothing new after 90 seconds. What is left, and what didn't work,
  goes behind the others the next time.
- **Limits of this.** T3's command line can't settle for one run only, so between the last check and T3 there is a moment (the start of
  the command). A change in it is reported, not repaired. If the process dies in that moment, nobody reports it. T3 can't be
  told to start a delegate it holds, or asked why it holds it; that is worked out from its runs.

## Commands

```bash
box router                                       # subscriptions, how long each lasts, latest decisions
box router on | off                              # enable or disable automatic subscription routing
box router successor on | off [--mode pickup|same-thread]
box router prefer|reserve|never|default NAME
box router why THREAD                            # why a thread went to its subscription
box router continue THREAD [--same-thread]       # start a lean /pickup thread (or switch in place)
box paused                                       # delegates that wait for a usage limit or restart after it
box paused cancel ID                             # call that restart off
```

## What is and isn't covered at launch

- **Covered at start:** agent `delegate_task` and `t3_thread_launch` calls (including on a single machine with two
  subscriptions), `box problems`, and `box crash`.
- **Rescued after failure:** threads started manually in T3's composer and scheduled tasks (T3 runs no pre-start
  hook for those).

## Optional routing for an existing subscription pool

When several subscriptions share one Messages endpoint, the normal router sees only one provider.
The optional adapter in [share/pool](../share/pool) lets each user pause a provider and route
`all` across the remaining models. It needs an existing, trusted, subscription-only proxy on the
same host. The proxy still chooses between accounts serving the same model. Configure it to retry
eligible credentials and allow independent sessions for child tasks.

New installations, joining machines and upgrades only receive source files. They start no listener
and leave all provider settings alone. For an opt-in deployment:

1. Build the adapter with `go build .` in the pool source directory. Run it as the user, in a
   private working directory on a trusted network. Set `PORT` to a free port. The listener uses
   HTTP on all interfaces, so use a private encrypted network or a local transport.
2. Create a private `policy.json` there. Set `proxy_port` to the local proxy port, `credentials`
   to a file containing the user's `API_KEY=...` line, `status` to the ranking file and
   `source_ips` to a list of allowed client IPs. Give each user a separate key. An optional
   `holds` object maps provider names to RFC 3339 expiry times. Restart the adapter after policy
   changes. Holds expire automatically. Keep these files out of the source directory.
3. Have the proxy's quota reader call `lib/sbpool.py`'s `capacity` once per enabled account with
   the plan size, remaining fractions, UTC resets and any refusal or cooldown. Call `weights`
   on those rows to get each priority and weight. Write a JSON object with a `ranking` array
   atomically. Each row needs `provider`, `model`, `new_priority`, `new_weight`, `unavailable`
   and `retry_at`. Use explicit subscription models only. No keys or account identifiers are needed.
   Refresh with a persistent calendar timer such as `OnCalendar=*-*-* *:00/5:00` and
   `Persistent=true`. Verify that the timer shows a next run after a reboot.
4. Point just that user's Messages provider at the adapter. Explicit model choices pass through.
   Auto uses the session ID to keep a stable preference while weights are unchanged. An exhausted
   account, a refusal or a timeout before the response starts lets another model try. Once output
   starts the request is never replayed. If all choices are cooling down, the response includes
   the earliest retry time. To undo, restore the original provider URL.
