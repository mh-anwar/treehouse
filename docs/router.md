# Usage-aware subscription router and thread successor

treehouse can spread new agent sessions across your AI subscriptions and rescue threads whose subscription hits a
long limit or stops working. Both parts are **off by default** and use only each provider's own official app and
sign-in (treehouse never ships, installs or configures a credential proxy).

## How it chooses a subscription (`lib/sbrouter.py`)

For each known quota window `w` (such as a 5-hour or weekly window) on a subscription `s`:

```text
lasts(s, w) = left_w * size_w / (max(measured_burn, agents * a) + recent_starts * a + a)
fits(s)     = for every known window w:
                lasts(s, w) >= min(time_until_reset_w, 2 h)
                and left_w * size_w >= first_request_allowance
score(s)    = lasts(s, longest_window) / max(time_until_reset_longest, 1 h) * preference
```

- **Refusals override percentages.** A subscription answering `429` gets growing pauses (`15 -> 30 -> 60 min` after
  3 refusals in 15 min); `402` or a weekly `429` marks it `out` until its reset; `401` or `403` ("plan ended" /
  "payment past due") marks it `dead`. Refusals are scoped by model, account, or organisation.
- **No silent refusal.** If every subscription is low, the router picks the non-refused one whose shortest window
  lasts longest and logs a warning.
- **Named models are respected.** At launch, a model the caller named is never substituted; only the sign-in
  instance (of the same provider) may change.
- **Multiple sign-ins of one provider.** Each T3 provider instance uses its own profile folder (`homePath` /
  `CLAUDE_CONFIG_DIR` / `CODEX_HOME`). The `claude` launcher skips the shared token file whenever
  `CLAUDE_CONFIG_DIR` points at a separate profile folder, and `ready_logins` checks each instance's own folder.

## Thread successor (`lib/sbroutermoves.py`)

A background tick scans T3's read-only database for threads whose latest run failed:

- **Short limits (< 20 min)** are left to T3's built-in retry.
- **Long limits (>= 20 min)** wait 2 minutes, then report (default) or switch the same thread to another
  subscription when `box router successor on` is enabled.
- **Dead accounts (401/402/403 plan ended)** mark the subscription dead and report or switch right away.
- **Safety checks:** queued, held, running, or approval-waiting threads never receive an automatic message (at most
  their provider is switched and the user is told); live delegates in the same checkout pause continuation until
  they finish; a durable `fsync` journal (`~/.sharedbox/router-moves.jsonl`) and a unique marker prevent duplicate
  sends after a timeout or crash; a thread moves at most 3 times in 24 hours.
- **New thread:** `box router continue THREAD --new-thread` starts a fresh thread to pick up the work when you ask.

## Commands

```bash
box router                                # subscriptions, how long each lasts, latest decisions
box router on | off                       # enable or disable automatic subscription routing
box router successor on | off             # enable or disable automatic same-thread switching
box router prefer|reserve|never|default NAME
box router why THREAD                     # why a thread went to its subscription
box router continue THREAD [--new-thread] # switch now, or start a fresh continuation thread
```

## What is and isn't covered at launch

- **Covered at start:** agent `delegate_task` and `t3_thread_launch` calls (including on a single machine with two
  subscriptions), `box problems`, and `box crash`.
- **Rescued after failure:** threads started manually in T3's composer and scheduled tasks (T3 runs no pre-start
  hook for those).
