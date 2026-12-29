# treehouse, for agents

This repo is written for AI coding agents: you install it, use it and fix it; people only read README.md.
treehouse (commands and paths still say `sharedbox`) turns a Linux machine into a fast, shared machine for
AI coding agents.

## Start here: what are you doing?

| You were asked to... | Read |
|---|---|
| Install treehouse on a machine | [INSTALL.md](INSTALL.md), start to finish. The human only clicks links, types codes, or says yes. |
| Set up a PC with a USB stick, from any computer | [docs/usb-stick.md](docs/usb-stick.md). A photo of a machine's screen with a code: [docs/screen-codes.md](docs/screen-codes.md) |
| Use a machine that already runs treehouse | `box help` (the same text as [share/HELP.md](share/HELP.md)); the rules every agent there gets are [share/AGENTS.md](share/AGENTS.md). |
| Link several machines | [docs/joining.md](docs/joining.md) (add, remove), [docs/multibox.md](docs/multibox.md) |
| Make a personal laptop faster | [docs/laptop.md](docs/laptop.md) (suggest, change only after a yes; add what you learn) |
| Change treehouse itself | The rest of this file. |

## Something in treehouse is broken: report it

If the installer, `box`, the dashboard or any treehouse part fails, and it isn't the user's own code or their
machine's hardware, file it upstream so it gets fixed for everyone:

    python3 ~/treehouse/lib/sbreport.py "what you ran, what happened, what you expected" [--log FILE]

(`box report-bug ...` is the same once treehouse is installed.) The issue is public. It removes machine, account, people's and project
names, IPs, emails, domains and secrets (describe treehouse's part only all the same), adds the treehouse version and the distro, then opens a GitHub issue with the GitHub CLI if
it's signed in, or prints a prefilled link for the human to click. Show the human the report before sending if
they asked to review reports (`UPSTREAM_ISSUES=ask`); `off` turns it off. Keep working around the problem.

## Changing treehouse

It may be live on someone's machine right now, so mistakes reach real people. Human-facing contribution notes
are in CONTRIBUTING.md.

Build changes to how machines work into treehouse, not only a running installation. Check three paths: a stranger's
first install, a machine joining an existing group, and an upgrade. Ship safe defaults, carry over the group's
choices, and leave hardware, identity and secrets local. Test the affected paths and state any remaining manual steps.

## Talking to the owner
- They are not a programmer and they reach you from another device. Short, plain replies. No jargon.
- Keep them in the loop: say in one line what you're doing before anything that takes more than a minute.
- **Never block the chat on tests.** Run anything slower than ~30s in the background, keep answering,
  report when it ends. If they send a new message, answer it; don't wait for the test first.
- Fix the thing they pointed at, then look for the same problem elsewhere (same helper, same pattern)
  and fix those too. Say what else you changed.

## Where things are
- `lib/sharedbox-web`: the website (dashboard `/_box/me`, owner pages, features): requests and form actions. What it
  shows is in `lib/sbweb*.py`, listed at the top of sharedbox-web (pages in sbwebpages, a tab's cards in sbwebservers,
  sbwebmachines, ...). HTML is built as Python f-strings; shared CSS is `CSS` in sbwebassets. Reuse its classes
  (`card`, `tile`, `note`, `pill`, `btn`) rather than inline styles. Result banners after a button press go through
  `notice()`.
- `lib/sharedbox-gate`: the public front door (proxy, logins, routing to T3).
- `lib/sharedbox-admin`: root-side actions the website and `box` ask for (messages it returns show up
  on the site verbatim, so write them as finished sentences). Its code is in `lib/sbadmin*.py` the same way as `box`:
  core, public, accounts, invites, telegram, requests, power, fed, main, join, sync, problems, owner, portal, spool, then `sbadmincli.py`.
  Tests: `sbtestenv.load_admin()`.
- `lib/box`: starts the CLI friends' agents use. Its code is in `lib/sbbox*.py`, one module per part, each importing
  only ones listed before it: core, ask, shell, agents, serve, people, t3, chat, skills, accounts, fed, crash, problems, news, t3tick, status,
  rules, machines, projects, portal, then `sbboxcli.py` (all commands and options). Tests: `sbtestenv.load_box()`. `share/AGENTS.md` + `share/HELP.md`: the rules every agent on the
  box gets. Keep AGENTS.md short: a rule stays there when breaking it does damage, or every session needs it; the rest is a
  topic in HELP.md. A problem that came up twice gets an entry in the topic `known` (See, Check, Do, Open), taken out when it is fixed.
- `lib/sbwarn.py`: early warnings (the hourly check; each kind also needs a line in `KINDS`, lib/sbproblems.py, and in
  share/crash-review/PROBLEMS.md). `lib/sbreserve.py`: the disk reserve, and the helpers for what is mounted where.
- `box screen` (a private screen for desktop programs): `lib/sbscreen.py` is the command, `sbscreenhost.py` the one program behind
  a screen, `sbscreenview.py` and `sbscreenpage.py` the page a person takes over in. `box check`: `lib/sbagentcheck.py`.
- `install.sh`: must stay additive and idempotent. Never restart sshd/tailscale/network/firewall, never reboot.
  On NixOS it only copies the code for the package (`--code-to`) and keeps the state outside the configuration
  (`--state-only`, at boot and after every switch); units, packages and the network are in `nix/` (docs/nixos.md).
- Friends' T3 Code: `sb-t3.socket` holds their T3 port (first of their block) and starts T3 on the first connection;
  T3 listens on the block's last port on the same Tailscale IP (never loopback: T3 then revokes pairings and
  Connect). The owner T3 runs the same way (OWNER_T3_PORT, default 3773, held by the socket) once the tick has
  moved it off T3's own `t3code.service`. `sharedbox-janitor tick` (every 10 min) runs `box _t3-tick` as each of
  those accounts: restarts T3 onto the box's version (T3_CHANNEL, stable by default; /etc/t3code/policy.json makes
  T3 refuse nightlies) once nothing has run in it for T3_RESTART_QUIET_MIN, puts it to sleep after
  T3_IDLE_STOP_HOURS with no client and no work (never in hackathon mode or with scheduled tasks on; the socket
  wakes it), and starts it for scheduled tasks. It also ends expired `box boost`s and refreshes agent rules,
  and stops database stacks nobody used for DB_IDLE_STOP_HOURS (lib/sbdbidle.py: no outside connection, no agent
  writing in that project, no agent mid-turn there; containers and data are kept, `docker start` brings them back).
- Owner rule: nothing may make agents slower, and no machine may freeze. Equal limits for everyone (owner included),
  no CPU caps, no naps of anything in use (T3's idle sleep only fires with no client and no work); unpushed work is
  never archived or deleted. The one queue: test/build containers take turns (DOCKER_JOB_SLOTS, bin/sharedbox-docker),
  because a pile of parallel containers freezes the whole machine; databases and servers are never limited.

## Checking a change
Run only what the change needs:
- Every change (~15 s): the ruff line and unit tests from CONTRIBUTING.md, plus `python3 tests/e2e_gate.py .`.
- Look-only changes (layout, CSS, copy), ~15 s: `tests/e2e_browser.py . --shots DIR --shots-only`, then
  actually look at the screenshots that changed (dark and light, 1280 and 390 wide) before saying it's fixed.
- Links, buttons, forms or flows changed: the full `tests/e2e_browser.py` (~8 min), in the background only,
  once before the deploy, not after every edit. Chromium: `~/.cache/ms-playwright/chromium-*/`.
- Say plainly what you did not check.

## Making boxes efficient
Every treehouse box should feel fast even when everyone is busy, and what one box learns, every box gets:
- Measure first and after (numbers in the commit message): `box tune`, `/proc/pressure/*`, the e2e benches.
- A setting that helps every box ships in the repo, never only on one machine: kernel settings in
  `etc/sysctl-*.conf` (one comment per setting saying why; nix/parts/core.nix reads every file there), runtime steps
  in `sharedbox-tune apply` (runs at install and every boot), and a matching check in `sharedbox-tune` CHECKS so
  `box tune` reports it. Must be safe live: no network restart, no reboot, nothing that drops security. One deliberate opt-in:
  `services.treehouse.machine.cpuMitigations = false` trades CPU side-channel protection between accounts for ~5-15% on older Intel CPUs.
  Default is on (protections kept); `box tune` offers the option, and it applies at the next restart.
- Machine-specific findings (desktop services, swap size, CPU power mode) are "owner" checks: suggestions only.
- Nothing turns off things people may use to save resources. The two idle timers are T3's sleep and the
  database idle stop above: neither fires while anything uses it, and both keep everything needed to come back.
  The smart janitor (lib/sbsweep.py, `sharedbox-janitor sweep` every 2 min, `box janitor`) only reports by default;
  with JANITOR_MODE=act it stops only what has proof nobody owns it (a finished agent session's leftovers, a job
  container whose `docker run` is gone) after a quiet period. Unknown counts as in use; anything a person might
  use (a terminal, tmux, an editor, a database, a busy process) is only shown. Agent detection: lib/sbagents.py.

## Words (docs/glossary.md)
- One word per thing, everywhere people read: machine (never "box" in prose), server, group server, database or
  container, agent session, friend, request, dashboard, T3 / the T3 app. "Sign in", never "log in". Real machine
  names. Every number says whose it is (yours, the whole machine). The list lives in `GLOSSARY` (lib/sbcommon.py);
  `python3 tests/glossary_doc.py` rewrites docs/glossary.md from it.
- No config keys, `sudo` commands, "sharedbox"/"provisioner" or raw errors in anything a person reads
  (tests/test_ui_lint.py).

## UI taste (the owner notices)
- No emojis, no "AI-sounding" copy, no decorative highlight strips. Sentences start with a capital letter.
- Icons must not depend on fonts: draw small marks as inline SVG, not ✓/✗ characters.
- Don't show a success check for something that has only started; use the in-progress state.
- Every page needs an obvious next step. Nothing should require a terminal, sudo, or pasting a token.

## Shipping
- Commit with an area prefix (`web:`, `box:`, `admin:`, ...). Push only when asked.
- **This repo is public: nothing about any real install.** No real machine names, hostnames, IPs, domains,
  account names, people's names, friends, hardware, or project names from the machine you're on, in code,
  comments, tests, docs, commits or PRs. Use made-up examples: boxes `birchbox`/`oakbox`, people `alice`/`bob`/
  `ada`, IPs `100.64.0.x`, domain `example.net`. Design notes describe the general case ("a slower box on
  Wi-Fi"), not a specific installation.
- PR descriptions are the record future agents search: what changed (a before -> after table for UI), why, what
  was removed, how it was tested, known limits. State each decision with its technical or product reason. Never
  attribute it to a person ("as requested", "per X") in PRs, commits or code comments, and never quote anyone's prompts.
- **Neutral wording** everywhere in this repo, PRs and commits included. The owner is an account type, not a person to
  talk about: write "the owner account", "the owner dashboard", "linked machines", "shared settings", never the
  possessive form (tests/test_ui_lint.py checks the files).
- The agent account has no sudo; never ask for root. To deploy: a release tagged `nixos-vX.Y.Z` (made by a person,
  CONTRIBUTING.md), then `box friends update` (or the owner "Update treehouse" button). It moves the `treehouse`
  input of `/etc/nixos` to that release and runs `treehouse-switch`; check `/var/lib/sharedbox/update.json`.
  Every machine also does this by itself each night (~02:30, `sharedbox-update --auto`, AUTO_UPDATE): only forward,
  and a version that doesn't come up healthy is switched back. So a stable release ships to every machine the next
  night; main alone ships nowhere. Nightly pre-releases of main are made automatically and reach only machines with
  UPDATE_FOLLOW=nightly.
  Changes to the installer itself that need root beyond that still go through the owner.
