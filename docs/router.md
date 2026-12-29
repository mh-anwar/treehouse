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
  throwing away cached context.
- **Long limits (>= 20 min)** wait 2 minutes, then report (default) or continue on another flat-rate subscription
  when `box router successor on` is enabled.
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

Works with the router off too. T3's database is only read; the one thing done to T3 is `t3 thread settle` (which switches a
planned restart off) and, for `box paused resume`, one `t3 thread send`.

- **What is used up.** Every run that ended on a usage limit in the last 8 days, until its reset time. For a direct sign-in the
  whole account; only the refused model behind a proxy (the model decides which account is asked), when the message names a model, or
  when another model worked on that sign-in since. A later turn that worked, or a fresh usage reading, ends it; a reading can
  extend it. Kept in `~/.sharedbox/pauses.json` (0600). `paused(home, instance, model, now)` answers for one start.
- **The same account on several machines.** `export()` lists the pauses with a short hash of the account, for `_route-info`
  (`"paused"`); `paused()` reads them from the cached answers. No thread, title, address or message leaves the machine.
- **Restarts.** Called off only with proof: the parent called `task_cancel` after the failure, an identical task started later and
  finished, the parent is archived or deleted, treehouse moved the thread, or another part said so (`hand_over()`). And only when T3
  planned the restart by itself: one that somebody asked for in the thread stays. A similar title, a copy still running or a
  settled parent is shown, not acted on. A delegate on another machine is called off there, over SSH, and asked again while that
  machine is silent.
- **Going on once.** A claim under a lock, then a marker in the message that is looked up in T3 before anything is sent. A timeout
  without a marker is `unsure` and never repeated. After a reset nobody confirmed, one piece of work per sign-in goes first.
- **Limits of this.** T3 can't be told to start a delegate it holds, or why it holds it; that is worked out from its runs. The pass
  runs every 10 minutes. Undoing a call-off means writing in the thread: T3 doesn't plan the restart again.

## Commands

```bash
box router                                       # subscriptions, how long each lasts, latest decisions
box router on | off                              # enable or disable automatic subscription routing
box router successor on | off [--mode pickup|same-thread]
box router prefer|reserve|never|default NAME
box router why THREAD                            # why a thread went to its subscription
box router continue THREAD [--same-thread]       # start a lean /pickup thread (or switch in place)
box paused                                       # delegates that wait for a usage limit or restart after it
box paused cancel ID | resume ID                 # call that restart off; go on after the reset
```

## What is and isn't covered at launch

- **Covered at start:** agent `delegate_task` and `t3_thread_launch` calls (including on a single machine with two
  subscriptions), `box problems`, and `box crash`.
- **Rescued after failure:** threads started manually in T3's composer and scheduled tasks (T3 runs no pre-start
  hook for those).
