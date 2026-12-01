# treehouse

Turn a spare Linux computer into a fast machine for AI coding agents that you and your friends can use from anywhere.

1. **It makes the machine faster for agents.** It tunes Linux for how coding agents actually work: tests run
   about 25% faster, three agents testing at once each finish sooner with less memory, and a busy machine
   doesn't freeze. Numbers [below](#what-it-tunes).
2. **You use it from anywhere.** Open your agents in the T3 app or a browser on your laptop or phone, through
   Tailscale or a public link where only people you invited can sign in.
3. **You can share it with friends.** Each friend gets their own account, the same fair limits as you, their own
   agents (Claude Code, Codex, opencode, Antigravity) and their own T3. No VPN or SSH keys needed on their side.

## Get started

On the computer you want to turn into a treehouse machine, open Claude Code or Codex and paste this:

```text
Install treehouse on this machine for me. Do every step yourself and keep your messages short and plain.

1. Clone it: git clone https://github.com/mh-anwar/treehouse ~/treehouse
2. Read ~/treehouse/INSTALL.md and follow it from start to finish. It covers the checks, the few
   questions to ask me, Tailscale, the dry run (sudo ./install.sh), the install
   (sudo ./install.sh --apply --admins <my account>), the public link, `box tune`, and the first invite.
3. Show me what the dry run will do and wait for my OK before installing.
4. I should only have to click a link, type a code, or approve something. Never ask me for a password or
   token in chat; if sudo needs my password, give me one short line to type.
5. When it's done, give me my dashboard link and a message I can send to my first friend.
```

Your agent asks you a few questions (which accounts are yours, an email for alerts, how friends connect), sends
you a Tailscale sign-in link, installs everything and checks that it works. The installer is safe on a machine
that's already in use: it never touches sshd, Tailscale, the firewall or your network settings, and never
restarts the machine. `./uninstall.sh` reverses it.

## What you get

| | |
|---|---|
| Dashboard | Live CPU and memory per person, disk use, running servers and sign-ins. |
| T3 for everyone | Each account has its own T3, in the browser or the T3 app, asleep when unused and back in seconds. |
| Agents ready to go | Claude Code, Codex, opencode, Antigravity, Node, Python, Go, Rust and browser libraries, updated nightly. Sign-ins are a link and a code. |
| Agents that know the rules | Every agent is told the machine's limits, ports and cleanup rules, and uses the `box` command to do setup itself (`box help` lists the topics). |
| Fair limits | Everyone, you included, gets 16 GB of memory guaranteed and can use more while it's free. CPU is shared equally. |
| Cleanup that never loses work | Caches are cleared when unused. A project is archived only when it's untouched for 20 days and fully pushed, and can be restored for 14 days. |
| Several machines | Link your machines: friends get the same account on each, `box run` sends a heavy command to the least busy one, and projects can live on all of them. See [docs/multibox.md](docs/multibox.md). |
| Group servers | Bots and game servers the whole group owns and can restart (`box shared`). |
| Alerts | A weekly health email, urgent alerts, and Telegram messages on your phone. |
| Terminal access | Friends' own laptop agents can set up `ssh treehouse` and VS Code Remote-SSH, through the public link. |
| Solo mode | Just you, no friends: everything above minus invites. |

## What it tunes

Measured on a fleet of four Intel Haswell machines, November 2026.

| Change | Result |
|---|---|
| Node 24 instead of the distro's Node 22 | Tests 25% faster, type checks 17%, installs 25%. Node starts 3x and npm 5x faster. |
| Agents get equal CPU priority | T3 had set them to background priority, which gave them about 9% of the CPU under load, down to 2%. |
| Test runners use half the cores per run | Three agents testing at once: 47 s down to 36 s each, 3.6 GB less memory. |
| SSH connections between your machines are reused | 170 ms down to 9 ms per command. |
| VMs use hardware acceleration | VMs boot 6.2x faster. |
| Disk writes are flushed in small steps | No multi-second stalls during big installs. |
| Memory protection | earlyoom, compressed memory (zswap), a guard against thrashing, and a watchdog that restarts a frozen machine. |
| Open-file limit 65536 | Large projects and many dev servers don't run out of open files. |
| Optional: CPU side-channel protections off | About 5-15% faster on older Intel. Off by default (protections stay on); only for a machine shared with people you trust. |

`box tune` shows what's set and what's left to improve on your machine.

## Requirements

- Linux with systemd, cgroup v2 and Python 3.12 or newer. Tested on Ubuntu 24.04; Debian and Arch are
  supported but newer, so please [open an issue](../../issues) with anything that breaks.
- An account with sudo on that machine, for the install.
- Tailscale on the machine. Friends don't need it if you use the public link.
- For the public link: a domain on Cloudflare (the free plan works). Friends sign in with an email code, only
  emails you invited get through, and nothing on the machine listens on the internet.

## More

- [INSTALL.md](INSTALL.md): the full install steps your agent follows.
- [docs/multibox.md](docs/multibox.md): linking several machines. [docs/glossary.md](docs/glossary.md): the words
  treehouse uses.
- [share/HELP.md](share/HELP.md): what `box help` tells agents, topic by topic.
- [SECURITY.md](SECURITY.md): how access is checked, and how to report a vulnerability.
- [CONTRIBUTING.md](CONTRIBUTING.md): plain Python and bash, nothing to build. Commands and paths still use the
  project's old name, `sharedbox`.

## License

[MIT](LICENSE)
