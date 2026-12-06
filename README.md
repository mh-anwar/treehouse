# treehouse

Turn a spare Linux computer into a fast machine for AI coding agents that you and your friends can use from anywhere.

1. **It makes the machine faster for agents.** It tunes Linux for how coding agents actually work: SSH between
   your machines is 19x faster, VMs boot 6x faster, tests run 25% faster, and three agents testing at once use
   3.6 GB less memory. A busy machine doesn't freeze. Numbers [below](#what-it-tunes).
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
you a Tailscale sign-in link, installs everything and checks that it works. The installer is safe on a machine
that's already in use: it never touches sshd, Tailscale, the firewall or your network settings, and never
restarts the machine. `./uninstall.sh` reverses it.

## What you get

Once it's set up, there's nothing to look after. The machine updates, cleans, repairs and restarts itself, and
only tells you when something needs a decision.

**Looks after itself**

| What | How |
|---|---|
| Updates itself | Security updates every night at 03:00 (Debian and Ubuntu), agents and tools at 05:00. T3 moves to the new version once nothing is running in it. |
| Restarts itself | Twice a week at 04:00 to clear memory leaks, waiting up to 2 hours for an agent that's mid-task. |
| Fixes its own network | Checked every minute. A dropped link, Wi-Fi dongle or Tailscale is brought back step by step; a restart is the last resort. |
| Never stays frozen | When memory runs out, the biggest build or test stops, never your agents. A hardware watchdog restarts a machine that froze. |
| Cleans up without losing work | Unused caches, old Docker images and stopped containers are cleared. A project is archived only when it's untouched for 20 days and fully pushed, and can be restored for 14 days. |
| Tells you only what matters | An hourly check emails urgent problems (disk, failed services, security), plus a weekly health email and Telegram messages on your phone. |

**For you and your friends**

| What | How |
|---|---|
| Dashboard | Live CPU and memory per person, disk use, running servers and sign-ins. |
| T3 for everyone | Each account has its own T3, in the browser or the T3 app, asleep when unused and back in seconds. |
| Agents ready to go | Claude Code, Codex, opencode, Antigravity, Node, Python, Go, Rust and browser libraries. Sign-ins are a link and a code. |
| Agents that know the rules | Every agent is told the machine's limits, ports and cleanup rules, and uses the `box` command to do setup itself (`box help` lists the topics). |
| Fair limits | Everyone, you included, gets 16 GB of memory guaranteed and can use more while it's free. CPU is shared equally. |
| Several machines | Link your machines: friends get the same account on each, `box run` sends a heavy command to the least busy one, and projects can live on all of them. See [docs/multibox.md](docs/multibox.md). |
| Group servers | Bots and game servers the whole group owns and can restart (`box shared`). |
| Terminal access | Friends' own laptop agents can set up `ssh treehouse` and VS Code Remote-SSH, through the public link. |
| Solo mode | Just you, no friends: everything above minus invites. |

## What it tunes

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/img/speed-dark.svg">
  <img alt="19x faster SSH between machines, 6.2x faster VM boot, 5x faster npm start, 1.6x faster T3 startup, 25% faster test runs, 3.6 GB less RAM with 3 agents testing" src="docs/img/speed-light.svg">
</picture>

Measured before and after on our own machines. Every setting ships with treehouse and is applied at install and
at every start, so each new machine gets it too.

**Built for how agents work**

| Boost | What changed | Result |
|---|---|---|
| **Fair CPU** | Agents in T3 get the same CPU priority as everything else | T3 had set them to background priority: on a busy machine they got about 9% of the CPU, down to 2%. |
| **1.3x** and **3.6 GB** | Test runners use half the cores per run | Three agents testing at once: 47 s down to 36 s each, with 3.6 GB less memory. |
| **1.6x** | Node keeps a compile cache for each person | T3 starts in 556 ms instead of 894 ms. |
| **19x** | SSH connections between your machines are reused | 170 ms down to 9 ms per command, so work spread over several machines doesn't wait. |
| **Agents survive** | When memory runs out, the biggest build or test stops first | Agents, SSH and T3 are protected, and a thrashing guard acts within seconds instead of letting the machine crawl. |
| **A fifth of the wait** | Agents wait for a notification instead of sleep loops | Sleep loops were a fifth of all agent command time. |
| **65536 open files** | Higher open-file limit for everyone | Large projects and many dev servers don't run out. T3 had been running with 1024 on some machines. |

**Faster tools**

| Boost | What changed | Result |
|---|---|---|
| **5x** | Node 24 instead of the distro's Node 22 | npm starts 5x faster and Node 3x. Tests and installs 25% faster, type checks 17%. |
| **6.2x** | VMs use hardware acceleration for every account | VM boot 4.37 s down to 0.70 s. |
| **Up to 10%** | CPU runs at full speed | Short commands, the kind agents run hundreds of, don't wait for the CPU to wake. |
| **Faster builds** | Fast linkers (mold, lld) and ccache installed; git set up for frequent calls | Agents run git many times a minute; commit graph, untracked cache and protocol v2 cut each call's work. |

**A machine that doesn't stall**

| Boost | What changed | Result |
|---|---|---|
| **1 GB cap** | Disk writes are flushed in small steps | Up to 6 GB could pile up on a 32 GB machine, causing multi-second stalls during big installs. |
| **512 MB-1 GB RAM back** | An unused crash-dump memory reserve is removed (Ubuntu 26.04 and later) | The machine restarts itself after a crash instead. |
| **100-150 MB RAM back** | System logs are capped and compressed | Less memory spent on logs nobody reads. |
| **More room in RAM** | Compressed memory (zswap) can use up to 30% of RAM | Memory spikes are absorbed in RAM before anything touches the disk. |
| **No daytime stalls** | SSD trim runs on Sunday at 03:30 | It can stall the disk, so it runs when agents are quiet. |

Optional: turning off CPU side-channel protections makes git, npm and tests about 5-15% faster on older Intel. It
stays on by default; turn it off only on a machine shared with people you trust.

`box tune` shows what's set and what's left to improve on your machine.

## Requirements

A machine with Linux on it. Give treehouse to your agent (above) and it sets up the rest.

## More

- [INSTALL.md](INSTALL.md): the full install steps your agent follows.
- [docs/multibox.md](docs/multibox.md): linking several machines. [docs/glossary.md](docs/glossary.md): the words
  treehouse uses.
- [share/HELP.md](share/HELP.md): what `box help` tells agents, topic by topic.
- [SECURITY.md](SECURITY.md): how access is checked, and how to report a vulnerability.
- [CONTRIBUTING.md](CONTRIBUTING.md): plain Python and bash, nothing to build. Commands and paths still use the
  project's old name, `sharedbox`.

## What it sends

On the first install, the installer downloads one empty file from this repo, so the project can count installs.
If treehouse fails, your agent reports the bug here as a GitHub issue, with names, addresses and secrets removed
(`UPSTREAM_ISSUES=off` in the settings turns that off). Nothing else leaves your machine.

## License

[MIT](LICENSE)
