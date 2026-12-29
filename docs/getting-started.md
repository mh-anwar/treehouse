# Your first treehouse machine

Start with one 64-bit Intel or AMD computer, internet access and a Tailscale account you control.
Use Ethernet if you can. Have a second device ready for sign-in and a separate copy of anything
you need to keep. You can use treehouse privately without a domain, friends or a second server.

## Choose a starting point

Give your coding agent the request for your setup. Leave passwords, keys and joining codes out of chat.

**Already running NixOS** · Give the agent access to the machine as your normal account with sudo.

> Set up https://github.com/mh-anwar/treehouse following INSTALL.md. Start with just me, private
> over Tailscale, with friend registration closed. Show me the proposed changes before switching,
> tell me when it will restart and verify the setup afterwards.

Setup keeps your existing NixOS configuration files. If you already use a flake, the agent must
integrate the module before switching. The normal path includes a reboot. The account running
sudo becomes the owner unless another owner is specified. Choose carefully. Agents working in
that account can use its permissions, including passwordless sudo if enabled.

**New PC or replacing its OS** · Start on a Mac, Windows or Linux computer with a spare USB stick
of at least 4 GB. The target PC needs UEFI with Secure Boot off.

> Use https://github.com/mh-anwar/treehouse and follow docs/usb-stick.md to prepare an installer.
> Show me the complete plan, including what gets erased and what access the owner account gets.
> Wait for my approval before writing. Verify the installed machine afterwards.

The [USB installer](usb-stick.md) erases the stick and one internal drive. To replace existing data
without a keyboard, approve the drive by model and serial suffix in advance. Otherwise the installer
checks for a completely blank drive, which can take hours. For unattended sign-in, prepare a one-use
Tailscale key privately. Otherwise scan the code at the PC. Keep the stick private. If setup pauses,
send your agent the [screen code](screen-codes.md), with any sign-in details cropped out.

## Check the first login

1. Ask the agent for the dashboard link printed by setup. Open it on **another device** signed in
   to Tailscale as the person who registered the server. The default address uses port 8090.
   A browser on the server itself cannot prove that you own it. If you see a friend signup page,
   check the Tailscale identity before creating any account.
2. Sign in with one provider on the dashboard. Choose **Open T3** and ask it to tell you which
   machine it is running on. The first download may take a few minutes. For Antigravity inside
   T3, also sign in under T3's **Settings → Providers**.
3. Ask the agent to complete [the installation checks](../INSTALL.md#6-check-it-works), then run
   `box status`, `box drives` and `box backup`. Ask for the dashboard health result, the backup
   destination, the last successful snapshot and the last restore test. A saved sign-in alone
   doesn't prove the provider accepts it. The agent can check with `box login codex --check` or
   `box login claude --check`.

## Decide what to enable

| Need | What to expect |
|---|---|
| Private access | Ask for `SOLO=1` to disable signups and invites. Otherwise check who can reach the server before sharing it. Tailscale signup normally starts open. [Cloudflare access](../INSTALL.md#cloudflare-login) is optional and defaults to closed signup. |
| Backups | Fresh installs look for a suitable second drive or linked backup machine. With no destination there is no backup. Upgrades can retain an older setting. Ask the agent to check `box help backup` and arrange separate dumps for databases and Docker volumes. |
| Notifications | NixOS defaults to immediate emergencies and decisions, with a daily digest for routine events. Ask the agent to configure and test [email](../INSTALL.md#4-email-only-if-they-gave-one) or connect Telegram and set a PIN. Verify receipt on your device. Email replies never start work. |
| Agent repairs | The problem agent starts off. Ask what it can do as your account before enabling it with `box problems on` across linked machines. [Signed repair merges](self-heal-merge.md) require separate repository setup. |
| More machines | [Join only trusted machines](joining.md). Ask the agent to verify `box machines check` and review subscription groups with `box login codex --machines` before copying credentials. |

## Know what happens during an outage

A powered-off server cannot send alerts about itself. For independent observation, add a trusted
machine and check the [Machines tab](uptime.md). Public site checks and a [standby for phone alerts](recovery.md)
need separate setup. For a server that won't start, ask the agent for `box record NAME` from another
linked machine. Keep a copy of the machine name and recovery instructions somewhere you can reach offline.

[Standby T3 history copies](successor.md#automatic-refresh-on-one-standby) are optional. Verify a restore
before relying on them. They do not restart live agents or move the public site. Automatic takeover is disabled.

## Privacy

Review [what treehouse records and sends](../README.md#what-it-sends) before inviting anyone. Ask your
agent to confirm the effective settings. Values fixed in [the NixOS configuration](nixos.md) override
dashboard changes. Keep secrets out of Nix files, which other local accounts can read.
