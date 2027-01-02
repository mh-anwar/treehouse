# treehouse

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/speed-dark.svg">
  <img alt="19x faster SSH between machines, 6.2x faster VM boot, 8x faster shell start, 1.6x faster T3 startup, 1.3x faster tests with 3 agents at once, 3.6 GB less RAM with 3 agents testing" src="docs/img/speed-light.svg">
</picture>

Turn a spare x86-64 computer running NixOS into a fast machine for AI coding agents that you and your friends can use from anywhere.

1. **It makes the machine faster for agents.** It tunes Linux for how coding agents actually work: SSH between
   your machines is 19x faster, every agent command starts 8x faster, and three agents testing at once each
   finish sooner with 3.6 GB less memory. A busy machine doesn't freeze. More [below](#what-it-tunes).
2. **You use it from anywhere, and your agents keep working.** Open your agents in the T3 app or a browser on
   your laptop or phone, through Tailscale or a public link where only people you invited can sign in. They run
   on the machine, so they don't stop when your laptop sleeps, closes or runs out of battery.
3. **You can share it with friends.** Each friend gets their own account, the same fair limits as you, their own
   agents (Claude Code, Codex, opencode, Antigravity) and their own T3. With Cloudflare login, friends need neither a VPN nor SSH keys.

## Get started

On Windows, macOS or Linux, plug in a spare USB stick (4 GB or larger) and paste this into your coding agent:

> Follow https://github.com/mh-anwar/treehouse/blob/main/docs/usb-stick.md to make and verify my installer.
> Discover what you can, join my existing group if I have one, and ask only for missing details.
> Keep secrets in private prompts. Show me both drives and wait for my yes before erasing anything.
> Stay with me through the first chat.

The target needs a 64-bit Intel or AMD PC with UEFI and Secure Boot off. Back up both drives first.

**[Set up your first machine](docs/getting-started.md)**. The guide includes a request you can
give your agent, the first sign-in, backup checks and options for outage alerts.

- **Already on NixOS?** Have your agent follow [INSTALL.md](INSTALL.md) from your own account.
  Expect one restart. If you already use a flake, the agent integrates the module first.
- **Starting with a spare PC?** Follow the [USB installer guide](docs/usb-stick.md). Approve the
  stick and installation drive before erasing anything. You can prepare sign-in and a
  [one-use joining code](docs/joining.md) before booting.

Start with one machine. A second trusted machine can [monitor the dashboard](docs/uptime.md),
[send emergency alerts](docs/recovery.md) and [save T3 history](docs/successor.md#automatic-refresh-on-one-standby).
Automatic takeover is disabled. Back up projects separately.

## What you get

Treehouse schedules updates, checks that the machine still answers after a switch, and tries to
recover from network trouble and failed boots. Boot fallback depends on the [boot setup](docs/nixos.md).
Check your backup and alert destinations before relying on recovery.

| | |
|---|---|
| T3 for everyone | Your own T3 in the browser or the T3 app, for you and each friend. |
| Agents ready to go | Claude Code, Codex, opencode, Antigravity and the usual languages. Sign-ins are a link and a code. |
| Fair limits | 16 GB of memory guaranteed each, more while it's free. CPU shared equally. |
| Project cleanup | Projects are archived only when untouched for 20 days and fully pushed. |
| Several machines | Link them: same accounts everywhere, heavy jobs go to the least busy one. [More](docs/multibox.md) |
| Dashboard and alerts | Live use per person, email and Telegram alerts. |
| Watch and take over | Your agent shows a web page or a desktop program; you watch it on your phone or laptop, take over to sign in or click, and hand it back. |
| Only a phone | Write to your own agent in Telegram; it works in your T3 on the machine and answers there. |

## What it tunes

The numbers at the top are measured before and after. Built for how agents work:

| Boost | What changed |
|---|---|
| **Fair CPU** | T3 ran agents at background priority (9% of the CPU, down to 2%, on a busy machine). Now they get an equal share. |
| **Memory pressure** | Heavy builds and tests run separately so they can be stopped before an agent. |
| **No stalls** | Disk writes are flushed in small steps, so big installs don't freeze the machine. |
| **Up to 1 GB RAM back** | An unused crash-dump reserve is removed and system logs are capped. |

`box tune` shows what's set on your machine and what's left to improve.

## Requirements

An x86-64 machine with [NixOS](https://nixos.org/download/) or a UEFI PC for the USB installer.
Use a Tailscale account you control and a second device for the first dashboard sign-in.

## More

- [INSTALL.md](INSTALL.md): the full install steps your agent follows. [docs/nixos.md](docs/nixos.md): how treehouse works
  on NixOS.
- [docs/multibox.md](docs/multibox.md): linking several machines. [docs/laptop.md](docs/laptop.md): what an agent can suggest to make your own laptop faster. [docs/glossary.md](docs/glossary.md): the words
  treehouse uses.
- [share/HELP.md](share/HELP.md): what `box help` tells agents, topic by topic.
- [docs/tools.md](docs/tools.md): every command line tool it installs, from `rg` to `ffmpeg`.
- [SECURITY.md](SECURITY.md): how access is checked, and how to report a vulnerability.
- [CONTRIBUTING.md](CONTRIBUTING.md): plain Python and bash, nothing to build. Commands and paths still use the
  project's old name, `sharedbox`.

## What it sends

- **Local monitoring** runs every minute. The owner can see resource use, process names and events
  across accounts. Friends can see their own data and machine-wide measurements. By default the
  telemetry database keeps minute samples for 14 days and hourly summaries and events for 400 days,
  subject to size limits. `TELEMETRY=0` stops that collection. Basic health checks continue.
- **Linked machines** can copy the metrics an account may read over its own SSH connection.
  [Subscription groups](docs/multibox.md#accounts-across-boxes) can also copy sign-ins between machines.
  Plan usage tracking is optional. See `box help telemetry`.
- **Public bug reports** from `box report-bug` can include the description, diagnostic details and
  selected log lines. The tool filters known secrets and identifying details. With GitHub signed in,
  it can file a public issue automatically. Set `UPSTREAM_ISSUES=ask` to review first or `off` to
  keep reports local. The install script also downloads an empty GitHub release file to count installs.
- **Connected services** receive the data needed for the features you use, including Tailscale,
  your AI providers and any email, Telegram or public access service you set up.

## License

[MIT](LICENSE)
