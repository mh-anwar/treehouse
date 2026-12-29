# Installing treehouse (instructions for an AI agent)

You are an AI coding agent (Claude Code, Codex, opencode, …) setting up **treehouse** for a person
(the *owner*) on an x86-64 machine. Sharing with friends is optional. Do every step yourself. The owner
may not be technical. Ask them only what is listed under "Ask first", plus anything needing a password
or a browser click. Keep your messages short and plain.

## Rules for you
- **Never ask the owner to paste a multi-line block into a terminal.** A pasted block can swallow
  password prompts, and lines get lost. If something has to run in their terminal, write a script to a
  file and give them **one short line** to type, e.g. `sudo bash /tmp/treehouse-step.sh`.
- **Never ask for passwords, tokens or app passwords in the chat.** If one is needed, write a script that
  reads it with `read -rs VAR </dev/tty` and saves it with mode 600, and have the owner run that.
- **sudo:** first try `sudo -n true`. If it works, run the root steps yourself. If it needs a password and
  you can't type it, bundle the root steps into one script and hand the owner the one-line command (see
  above). Never use `sudo -S` with a password from the chat.
- **Don't break a live machine.** Don't edit sshd, Tailscale, networking or the firewall yourself. The setup command
  changes them the safe way: it checks the new system for up to 5 minutes and switches back by itself if the
  machine stops answering. It restarts the machine once at the end; tell the owner before you start.
- **If treehouse itself fails:** `box report-bug "what you ran, what happened, what you expected"` files a GitHub issue
  with personal details removed, or prints a prefilled link (before `box` exists: `python3 lib/sbreport.py "..."` from a
  clone of this repo). Pass the link on to the owner in one line ("Reported this treehouse bug: <link>"), then keep
  going.

## 0. Where are you?
Run `hostnamectl; cat /etc/os-release; id; systemctl --version | head -1; python3 --version`.
- If you are **not** on the server (e.g. you're on a personal laptop), ask for the server's SSH address,
  check `ssh <server> true` works, and run every command below over `ssh <server> '…'`. When the install is
  done, offer to make the laptop itself faster with [docs/laptop.md](docs/laptop.md) (suggestions only, light
  checks, nothing changed without a yes).
- **NixOS** (`ID=nixos` in /etc/os-release): go on with step 1.
- **A machine that already runs treehouse on Debian/Ubuntu**: it moves to NixOS in place, keeping its files, accounts
  and settings: [docs/nixos.md](docs/nixos.md) section 7. Skip the rest of this file.
- **Any other system, or an empty drive**: treehouse is a NixOS add-on. Make a USB stick from the person's own computer with
  [docs/usb-stick.md](docs/usb-stick.md): you show one plan, they say go, and the stick installs NixOS and treehouse
  together. The plan describes which stick and installation drive may be erased. After first boot,
  apply the access and notification choices from step 3 and continue from step 4.

## 1. Ask first (one message, all at once)
1. **Owner and admins.** Confirm which account should run T3 and receive alerts. Suggest the current
   non-root user (`id -un`). Other admin accounts also get elevated access. Resource limits still apply.
   For one person, set `SOLO=1` and skip questions 3 and 4 and steps 5 and 7. Keep the machine private
   to that person in Tailscale until the access settings are verified.
2. **Email for alerts** is optional. Ask whether they want email and which SMTP service to use.
   NixOS defaults to quiet notifications, with emergencies and decisions right away, routine news
   in a digest and the weekly report available on demand.
3. **How friends connect.** Don't make the owner choose from jargon. Ask one question, "Do you have a
   domain on Cloudflare?" (check yourself first if you can), and recommend the route that fits:
   - **Cloudflare login (most secure, recommended if they have a domain on Cloudflare):** friends open
     `https://box.<their-domain>` on any device and log in with an email code. Only emails the owner
     invited ever reach the machine. The owner clicks one pre-filled link and copies one token; you do
     everything else, including turning on Cloudflare Zero Trust.
   - **Private (Tailscale only):** nothing is exposed at all. Each friend installs Tailscale and the owner
     shares the machine with them in the Tailscale admin console. Good for a few technical friends; free
     Tailscale limits how many people you can add.
4. **Who can join:** "only people you invite" (recommended; you or your agent run `box invite`) or "anyone
   you've shared the machine with on Tailscale". This is `JOIN_MODE` = `closed` / `open`; it only affects
   Tailscale self-signup at `/join`, where the account is created right away (there is no approval step).
   Invites always work. With the Cloudflare login it defaults to `closed` when unset. Without Cloudflare,
   `box invite` sends friends to `/join`, so that setup needs `open`.
5. **Preinstalled tools:** "full" (recommended: common dev tools, so agents rarely stop to install anything) or
   "minimal" (git, build tools, Python/Node/Go/Rust). No answer, or "whatever you think": full.
   Anything else installs later in about a minute with `box install PKG`, no admin needed.

## 2. Before you start
- Run the setup from the owner account with `sudo`: that account becomes the owner account in treehouse.
- **SSH key:** SSH takes keys only once the owner has one in `~/.ssh/authorized_keys`. If you came in over SSH with a
  password, add the owner account's public key first.
- **Extra disks** are mounted only when their label starts with `data`, or when you name them (`--data-disk UUID`).
  Nothing is ever formatted.

## 3. Set it up
```
sudo nix --extra-experimental-features 'nix-command flakes' run github:mh-anwar/treehouse#setup
```
It checks the machine, writes `/etc/nixos/{flake.nix,treehouse.nix,treehouse-packages.json}` beside the existing
configuration, switches, prints a Tailscale sign-in link and restarts once. Run it in the background and send the
owner **only that link** to open and approve. If `/etc/nixos` already is a flake, it prints the lines to add instead.
What each step does, and joining other machines (`box machines add NAME` on the main one, its code in `--join-code-file FILE` here):
[docs/nixos.md](docs/nixos.md) section 2, [docs/joining.md](docs/joining.md).

Tell the owner what will change in 5-8 plain bullets before you run it. Mention the parts that matter on a machine
already in use: the janitor archives git projects untouched for 20 days in *friends'* homes, and only once they're
fully pushed (restorable for 14 days); every account, the owner account included, gets the same limits (16 GB RAM
guaranteed, no CPU cap); the firewall lets in Tailscale and SSH from private networks only; and the machine restarts
twice a week (Wed and Sun at 04:00; it waits up to 2 hours for agents that are mid-turn).

Then put the answers from step 1 into the `services.treehouse = { ... }` block of `/etc/nixos/treehouse.nix` and run
`sudo treehouse-switch`:
```nix
settings = {
  JOIN_MODE = "closed";              # question 4: "closed" or "open"
  MAIL_TO = "ada@example.net";       # question 2
  TOOLS_PROFILE = "full";            # question 5
  ADMIN_USERS = "ada";               # comma-separated if more than one, owner first
  # SOLO = "1";                      # one person only, disables invitations too
};
```
A setting fixed there can't be changed from the dashboard. One the owner may want to change later goes into
`/etc/sharedbox/sharedbox.conf` instead (`KEY=value`, last line wins). Never put a password or token in either: files
in /etc/nixos end up readable by every account.

The coding agents and toolchains download in the background for a few minutes after the first start.

## 4. Email (only if they gave one)
Set `MAIL_TO` to the recipient and `SMTP_HOST`, `SMTP_USER`, `MAIL_FROM` and `SMTP_PORT` for their
provider. Port 465 uses TLS from the start. Other ports use STARTTLS. Store the password only in
the root-only file named by `SMTP_PASSWORD_FILE` (default `/etc/sharedbox/smtp-password`, mode 0600).
Use a private input prompt. Run `sudo sharedbox-health test-email` and confirm receipt.

For Gmail, use an **app password**. The owner opens https://myaccount.google.com/apppasswords (2-Step
Verification must be on), creates one named `treehouse`, and keeps it to type in a moment. Write this
script and have the owner run it with one line (`sudo bash /tmp/treehouse-email.sh`):
```bash
#!/bin/bash
set -u
read -rsp "Paste the 16-letter app password, then Enter: " P </dev/tty; echo
P=${P// /}; [[ ${#P} -eq 16 ]] || { echo "Expected 16 letters, got ${#P}. Run it again."; exit 1; }
install -m 600 -o root -g root /dev/null /etc/sharedbox/smtp-password
printf '%s\n' "$P" > /etc/sharedbox/smtp-password; unset P
sharedbox-health test-email && echo "Sent. Check your inbox."
```
Ask the owner to confirm the test email arrived.

## 5. Connect friends (the route from question 3)

### Cloudflare login
The gate also checks Cloudflare's signed login token on every request, and the tunnel only makes outbound
connections, so nothing on the box listens on the internet.
1. Send the owner this pre-filled link. Tell them to check the summary, click **Continue to summary** and then
   **Create Token**, and copy the token:
   https://dash.cloudflare.com/profile/api-tokens?permissionGroupKeys=%5B%7B%22key%22%3A%22argotunnel%22%2C%22type%22%3A%22edit%22%7D%2C%7B%22key%22%3A%22access%22%2C%22type%22%3A%22edit%22%7D%2C%7B%22key%22%3A%22access_acct%22%2C%22type%22%3A%22edit%22%7D%2C%7B%22key%22%3A%22dns%22%2C%22type%22%3A%22edit%22%7D%2C%7B%22key%22%3A%22zone%22%2C%22type%22%3A%22read%22%7D%5D&accountId=*&zoneId=all&name=treehouse
   If the list doesn't include **Cloudflare Tunnel · Edit**, they add it with **+ Add more** (Cloudflare
   doesn't support pre-filling every permission). The full list is: Account · Cloudflare Tunnel · Edit;
   Account · Access: Apps and Policies · Edit; Account · Access: Organizations, Identity Providers, and
   Groups · Edit; Zone · DNS · Edit; Zone · Zone · Read.
2. Get the token into `/etc/sharedbox/cloudflare-token` (root, mode 600) without it ever entering the chat:
   - If your harness has a secure secret prompt that saves to a file, use it, then
     `sudo install -m 600 -o root -g root <that file> /etc/sharedbox/cloudflare-token`.
   - Otherwise have the owner type this one line; it asks for the token without showing it, then for the
     hostname and their email: `sudo bash /usr/share/sharedbox/cloudflare-setup.sh`
3. Pick the hostname yourself (e.g. `treehouse.<domain>`, a subdomain that has no DNS record yet, so no existing
   site is touched), then run:
   `sudo sharedbox-admin cloudflare setup --hostname <host> --owner-email <owner email>`
   It turns on Zero Trust if it isn't on yet (free plan, a team name picked for them). It also creates the
   tunnel, DNS record, email-code login and Access app, and starts `cloudflared` with the gate.
   It is safe to re-run. If it names a missing permission, the owner edits the token and you run it again.
4. Check: `sudo sharedbox-admin cloudflare status`. Also `curl -sI https://<host>/` should redirect to
   `<team>.cloudflareaccess.com`.
5. Setup also turns on **SSH through Cloudflare** for friends' laptops: a second hostname (`SSH_HOST`; default
   `<first label>-ssh.<rest>`, e.g. `treehouse-ssh.example.com`, which Cloudflare's free certificate covers) is
   routed by the tunnel to sshd on `localhost:22`, behind an Access app on the same allow list. Nothing about
   sshd changes. On a box set up before this existed: `sudo sharedbox-admin cloudflare ssh`. Friends then paste
   the prompt from their page (`/_box/me`, "Use the box from your own computer's agent") into their own
   Claude Code / Codex, which sets up `ssh treehouse` by itself. `SSH_HOST=off` in the config skips it.

Tailscale Funnel is no longer a public mode: with `PUBLIC_URL` set but `PUBLIC_MODE` not `cloudflare`, the
public front door stays off. Use the Cloudflare login above instead.

### Private (Tailscale only)
There's nothing to set up. For each friend, the owner opens the Tailscale admin console → **Machines** →
this machine → **Share…**. `box invite` prints the matching message.

## 6. Check it works
- Give the owner the dashboard address printed by setup. Verify access from their other Tailscale
  device, one provider sign-in and a reply in T3. See [the first login](docs/getting-started.md#check-the-first-login).
- Check `box backup` and `box drives`. Report a missing destination or untested restore explicitly.
- `systemctl is-active sharedbox-web sharedbox-tick.timer sharedbox-janitor.timer`
- `curl -s http://$(tailscale ip -4 | head -1):8090/healthz` prints `ok`. This is the real check: before
  Tailscale is signed in the website restarts every 2 minutes and `is-active` can still say "active".
- `sudo sharedbox-health report | head -40` reads sensibly
- `box shared ls` runs (as the owner account) and `sudo sharedbox-admin shared-sync` lists the friends and
  admins in `sbshared` (the group that may edit shared servers)

Fix anything that's down (`journalctl -u <unit> -n 40`) before you report success.

Then make the machine itself efficient: run `box tune`. Everything under "should already be set by treehouse"
must be fixed now (`sudo treehouse-switch`; if a setting won't stick, find what overrides it). Read the
"for the owner" items and `box help tune`, look for more on this particular machine (it may be a laptop or a
desktop with leftovers a server doesn't need), and tell the owner in plain words what you'd change and what it
would cost them. Never turn off a service yourself. Anything that would help every treehouse box goes back
into treehouse (see "Making boxes efficient" in CLAUDE.md).

## 7. Invite the first friend
Only when the owner wants to invite someone, run `box invite --note "<who>"` as the owner account (no sudo; it works for every account of question 1) and give the
owner the message it prints, ready to paste to a friend. With the Cloudflare public link, add the friend's email: `box invite --email sam@example.com --note "Sam"`. That email is
allowed in through Cloudflare Access, and the friend logs in with it from then on. With a public link,
`box invite` creates the friend's account right away (name from `--username`, else picked per
`AUTO_USERNAMES`), so the friend signs in with their email without a signup form. `--no-create` gives the old signup link; `box invite --json` returns `username`, `link`,
`email` and `expires` if you're sending invites yourself.
Finish with a short summary:
- what's running
- the dashboard link (`http://<tailscale-name>:8090/`)
- how to invite more friends (`box invite`, or just ask an agent to do it)
- that `services.treehouse.enable = false` in `/etc/nixos/treehouse.nix` and `sudo treehouse-switch` turn it off
- if you ran from their laptop: what [docs/laptop.md](docs/laptop.md) would change on it, and what each costs
