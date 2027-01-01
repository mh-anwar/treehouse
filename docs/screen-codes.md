# The codes on a treehouse screen

Generated from `CODES` in lib/sbconsole.py by tests/screen_codes_doc.py.

The USB installer and a new machine's login screen always show one state with a fixed code. A person sends a photo of the
screen (nothing private is on it); you look the code up here. On the machine itself `treehouse-screen --json` prints the
same state as data, and the installer keeps its own in `/run/treehouse/installer.json`.

| Kind | Heading | Meaning |
|---|---|---|
| wait | PLEASE WAIT | Nothing to do. This goes on by itself. |
| act | YOUR TURN | This goes on once you have done that. |
| broken | SOMETHING BROKE | This doesn't go on by itself. |
| partly | READY, BUT SOMETHING IS MISSING | You can use the machine. Part of it isn't there yet. |
| ready | READY | The setup is finished. |

## On the USB installer

| Code | Kind | The screen says | What you do |
|---|---|---|---|
| TH-10 | wait | **Starting the installer.**  | Nothing. If it stays for minutes, the stick is slow or damaged. |
| TH-11 | act | **The questions on this screen.** Answer them with the keyboard. Nothing is erased before you type ERASE at the end. | Help with the answers. For an installation without questions, make the stick with answers (docs/usb-stick.md). |
| TH-12 | act | **No internet yet.** Plug in a network cable, try another USB Wi-Fi adapter or turn on the phone hotspot saved on the stick. The installer keeps trying. | Check the router and the adapter. A wrong password looks the same. Make the stick again with the right password, or use a cable. |
| TH-13 | act | **No drive to install on.** This computer has no built-in SATA or NVMe drive of 60 GB or more. Put one in, or check its cables. | USB drives never count. A drive that is there but not listed: check the SATA mode in the firmware (AHCI, not RAID). |
| TH-14 | act | **Which drive may be erased?.** No eligible drive was verified blank, so none is erased without you. Pick one with the keyboard, or make the stick again for one of the drives below. | Show the person the list, let them choose, then make the stick again with --drive and the end of that drive's serial number. Never choose for them. |
| TH-15 | wait | **About to erase a drive.** Everything on the drive below will be deleted in (seconds) seconds. To stop it, switch the computer off now. | Nothing, unless this is the wrong drive: then the computer has to be switched off now. |
| TH-16 | act | **Started the old way.** Restart, open the boot menu (often F12, F9 or Esc) and pick the entry for this USB stick that says UEFI. If there is none, turn UEFI on and Legacy or CSM off in the computer's setup (often F2, F10 or Del). | The computer started the stick through legacy BIOS; treehouse needs UEFI. |
| TH-17 | act | **The planned drive isn't here.** This stick was made to erase one certain drive, and this computer doesn't have it. No other drive is touched. Put that drive in, or make the stick again. | The answers name a drive (docs/usb-stick.md, --drive). Compare it with the drives on this screen; is it the right computer? |
| TH-18 | wait | **Signing in to Tailscale.**  | Nothing. If it ends in TH-31, the key on the stick can't be used. |
| TH-19 | act | **A drive holds a copy of a treehouse system.** The drive below can't start by itself, but it may be the only copy of somebody's machine, so nothing is erased. Take that drive out, then start the computer again. | A data or backup drive with a treehouse system's files on it, without a boot partition. Ask whose it is before anything else. |
| TH-20 | wait | **Preparing the drive.**  | Nothing. |
| TH-21 | wait | **Downloading and installing.** Several GB are downloaded. How long that takes depends on your internet connection. | Nothing while the amount written keeps growing. If it stands still for 15 minutes, check the internet connection. |
| TH-22 | wait | **Finishing the installation.**  | Nothing. |
| TH-23 | wait | **Installed. Restarting into the new machine.** The restart is part of the installation. You can take the USB stick out now. | Nothing. After the restart the machine's own screen goes on (codes from TH-50). |
| TH-24 | wait | **Starting the treehouse machine on this computer.** This computer already has treehouse, so nothing is installed or erased. It restarts from its own drive now. You can take the USB stick out. | Nothing. To install again on purpose, use a stick without answers and choose the drive on the screen. |
| TH-25 | act | **Take the USB stick out.** This computer already has treehouse, but it keeps starting from the USB stick. Take the stick out, then switch the computer off and on. | The firmware ignores a one-time start from another drive. Without the stick it starts normally; put the built-in drive before USB in the firmware's boot order. |
| TH-26 | wait | **That didn't work. Trying again.** Try (next) of (tries) starts in a minute. | Nothing yet. The last screen names the cause if all tries fail. |
| TH-27 | wait | **Checking for a blank drive.** Read (percent)% of the drive. Checking the whole drive can take hours. The installer checks again before erasing. | Let the check finish. A plan naming the exact drive skips this check only with permission to erase it. |
| TH-28 | act | **Installed, but the USB stick may still hold your answers.** Take the stick out and keep it private. The computer restarts in a minute. | The installer could not verify removal of the answers. Keep the stick private and erase it before reuse. If it leaves your control, replace the Wi-Fi password and revoke any unused keys and codes. |
| TH-30 | broken | **The answers on this stick can't be used.** Make the stick again. | The answers are damaged or incomplete. treehouse-stick checks them all, so make the stick again with it. |
| TH-31 | broken | **Tailscale didn't accept the key.** Make the stick again with a new one-time key. | The key on the stick was used before, has expired or was revoked. A new one: docs/usb-stick.md. |
| TH-32 | broken | **The machines to join weren't found.** The stick names other treehouse machines, and Tailscale doesn't know them. | Check the names given with --join and --others against Tailscale's list of machines, then make the stick again. |
| TH-33 | broken | **The drives changed.** The drive that was picked is gone, or can't be told apart from another one. | The same drive (model, size, serial number) has to be there right before it is erased. Start again with only the drive that should be erased plugged in. |
| TH-34 | broken | **The drive can't be prepared.** The drive may be broken, locked or still in use. | Partitioning or formatting failed. Try another drive, or check this one (smartctl) from the installer's prompt. |
| TH-35 | broken | **The download failed.** Check the internet connection, then start the computer again. | The treehouse release couldn't be looked up or downloaded from GitHub or NixOS's cache. |
| TH-36 | broken | **The installation failed.** Start the computer again to try once more. | nixos-install stopped with an error; the last lines are in /run/treehouse/install.log on the stick's system. Report it if a second try ends the same way. |
| TH-37 | broken | **The installation is incomplete.** Start the computer again to try once more. | A part the first start needs isn't on the drive; /run/treehouse/install.log names it. Report it. |
| TH-38 | broken | **The chosen app could not be loaded.** Check the internet connection. Ask your agent to check the app version before trying again. | Check the pinned flake and its default module or package. Omit the app to use T3. |
| TH-39 | broken | **The installer stopped.** Start the computer again to try once more. | An unexpected error; /run/treehouse/install.log has it. Report it. |

## On an installed machine

| Code | Kind | The screen says | What you do |
|---|---|---|---|
| TH-50 | wait | **Setting up.**  | Nothing for the first 15 minutes. Then: journalctl -b -u treehouse-setup |
| TH-51 | wait | **Downloading the coding agents.** The machine can already be used. The coding agents and their tools are still on their way. | Nothing. Progress: journalctl -fu treehouse-tools-first |
| TH-52 | act | **Sign this machine in to Tailscale.** Scan this code with your phone, or open the link on another device, and approve. | The person signs in; there is no other way in for now but SSH on the home network. The link works once. |
| TH-53 | act | **No internet.** Plug in a network cable, try another USB Wi-Fi adapter or turn on your saved phone hotspot. Setup resumes by itself. | The machine has no working way to the internet. Wi-Fi: /etc/sharedbox/wifi/wpa_supplicant.conf |
| TH-54 | wait | **Restarting by itself.** (why) | Nothing. If it does this more than 3 times in a row, look at the health gate: journalctl -b -1 -u treehouse-health-gate |
| TH-56 | act | **Signed out of Tailscale.** This machine was signed in before. Your other devices can't reach it over Tailscale. Ask your agent. | Over SSH on the home network: sudo tailscale up. If the key expired, turn key expiry off for this machine. |
| TH-60 | ready | **Everything is set up.** Open (address) on your phone or laptop. (next) | Nothing. |
| TH-61 | partly | **Not everything was downloaded.** Missing: (missing). (again) | journalctl -u treehouse-tools-first, then: sudo sharedbox-tools install |
| TH-62 | partly | **An update didn't start.** The machine runs the version before it. Everything else works. | The newest installed version didn't start, so the last good one runs: journalctl -b -1, treehouse-switch status |
| TH-70 | broken | **The setup didn't finish.** Send a photo of this screen to your agent. | journalctl -b -u treehouse-setup shows why; systemctl restart treehouse-setup tries again. |
| TH-71 | broken | **The dashboard doesn't answer.** Send a photo of this screen to your agent. | systemctl status sharedbox-web; journalctl -b -u sharedbox-web |

A machine that restarts by itself says why first:

- `health-gate`: This version of the system couldn't be reached over the network. After 3 tries the version before it comes back.
- `deadline`: The start took too long.
- `net-guard`: The network has been down for a long time, and a restart is the last thing left to try.
- `updates`: An update needs a restart, planned for (at).
- `scheduled`: The regular restart, planned for (at).
- `other`: A restart is planned for (at).
