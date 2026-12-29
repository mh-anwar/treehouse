# treehouse

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/speed-dark.svg">
  <img alt="19x faster SSH between machines, 6.2x faster VM boot, 8x faster shell start, 1.6x faster T3 startup, 1.3x faster tests with 3 agents at once, 3.6 GB less RAM with 3 agents testing" src="docs/img/speed-light.svg">
</picture>

Turn a spare Linux computer into a fast machine for AI coding agents that you and your friends can use from anywhere.

1. **It makes the machine faster for agents.** It tunes Linux for how coding agents actually work: SSH between
   your machines is 19x faster, every agent command starts 8x faster, and three agents testing at once each
   finish sooner with 3.6 GB less memory. A busy machine doesn't freeze. More [below](#what-it-tunes).
2. **You use it from anywhere, and your agents keep working.** Open your agents in the T3 app or a browser on
   your laptop or phone, through Tailscale or a public link where only people you invited can sign in. They run
   on the machine, so they don't stop when your laptop sleeps, closes or runs out of battery.
3. **You can share it with friends.** Each friend gets their own account, the same fair limits as you, their own
   agents (Claude Code, Codex, opencode, Antigravity) and their own T3. No VPN or SSH keys needed on their side.

## Get started

On the machine, open Claude Code or Codex and paste this:

```text
Set up treehouse on this machine for me: https://github.com/mh-anwar/treehouse
Clone it to ~/treehouse and follow its AGENTS.md. I should only have to click a link, type a code, or say yes.
```

Your agent asks you a few questions (which accounts are yours, an email for alerts, how friends connect), sends
you a Tailscale sign-in link, installs everything and checks that it works. Your own NixOS configuration stays as it
is; if the machine stops answering after the change, it goes back to how it was by itself. It restarts once at the end.

### Installing on another PC

Use the [USB installer guide](docs/usb-stick.md) for a PC with UEFI. You can prepare the network,
account and [one-use joining code](docs/joining.md) before booting. A populated drive needs an
explicit choice in the plan. Without one the installer checks the entire drive for a blank pattern,
which can take hours. Keep the stick and any private answer files under your control.

### Recovering from an outage

You can start with one machine. The [uptime report](docs/uptime.md) distinguishes a dashboard failure
from time that nobody observed. To check public sign-in and the tunnel too, opt in on a machine that
can reach the public site. Set up [emergency alerts](docs/recovery.md) before relying on email or Telegram.

With a second trusted machine, ask your agent to [enable T3 history copies](docs/successor.md#automatic-refresh-on-one-standby)
there. The Machines tab shows when a standby last saved history and tested a restore. Back up projects
separately. A restore test does not resume live processes or redirect the public site. Automatic takeover
remains disabled.

## What you get

**Zero upkeep.** Every night it updates itself, the agents and the security fixes, and undoes any update
that breaks something. It cleans up, repairs its own network, recovers from freezes and restarts twice a week.
You hear from it only when something needs you.

| | |
|---|---|
| T3 for everyone | Your own T3 in the browser or the T3 app, for you and each friend. |
| Agents ready to go | Claude Code, Codex, opencode, Antigravity and the usual languages. Sign-ins are a link and a code. |
| Fair limits | 16 GB of memory guaranteed each, more while it's free. CPU shared equally. |
| Never loses work | Projects are archived only when untouched for 20 days and fully pushed. |
| Several machines | Link them: same accounts everywhere, heavy jobs go to the least busy one. [More](docs/multibox.md) |
| Dashboard and alerts | Live use per person, email and Telegram alerts. |
| Only a phone | Write to your own agent in Telegram; it works in your T3 on the machine and answers there. |

## What it tunes

The numbers at the top are measured before and after. Built for how agents work:

| Boost | What changed |
|---|---|
| **Fair CPU** | T3 ran agents at background priority (9% of the CPU, down to 2%, on a busy machine). Now they get an equal share. |
| **Agents survive** | When memory runs out, the biggest build or test stops first, never your agents. |
| **No stalls** | Disk writes are flushed in small steps, so big installs don't freeze the machine. |
| **Up to 1 GB RAM back** | An unused crash-dump reserve is removed and system logs are capped. |

`box tune` shows what's set on your machine and what's left to improve.

## Requirements

A machine with [NixOS](https://nixos.org/download/) on it. Give treehouse to your agent (above) and it sets up the rest. For an
empty drive or an old PC, your agent makes a USB stick on your own computer ([docs/usb-stick.md](docs/usb-stick.md)): you say go
once, start the PC from it, and scan one code.

## More

- [INSTALL.md](INSTALL.md): the full install steps your agent follows. [docs/nixos.md](docs/nixos.md): how treehouse works
  on NixOS.
- [docs/multibox.md](docs/multibox.md): linking several machines. [docs/laptop.md](docs/laptop.md): what an agent can suggest to make your own laptop faster. [docs/glossary.md](docs/glossary.md): the words
  treehouse uses.
- [share/HELP.md](share/HELP.md): what `box help` tells agents, topic by topic.
- [SECURITY.md](SECURITY.md): how access is checked, and how to report a vulnerability.
- [CONTRIBUTING.md](CONTRIBUTING.md): plain Python and bash, nothing to build. Commands and paths still use the
  project's old name, `sharedbox`.

## What it sends

On the first start, treehouse downloads one empty file from this repo, so the project can count installs.
If treehouse fails, your agent reports the bug here as a GitHub issue, with names, addresses and secrets removed
(`UPSTREAM_ISSUES=off` in the settings turns that off). Nothing else leaves your machine.

## License

[MIT](LICENSE)
