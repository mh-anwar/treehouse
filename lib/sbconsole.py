"""What a treehouse machine says on its own screen, before anyone can reach it any other way (docs/screen-codes.md).

One table, CODES: every state has a fixed code, a kind (wait, your turn, broken, ready, ready but something is missing),
what it means for the person in front of it, and what their agent does about it. The USB installer
(nix/tools/treehouse-install) and an installed machine's login screen (lib/treehouse-screen) show the same screens from it.

A state is data: {"code", "kind", "erased", "data", "since", ...}, kept as JSON beside the screen. The programs decide the code
from facts (a unit's state, an exit code), never from words in some output, and whoever reads it (an agent, a test) reads the
code. The screen shows only the table's own sentences and the values they name, so nothing private can get on it by accident:
no account, address, network name, key or program output. A photo of it is safe to send around.

Stdlib only, and no other treehouse module: it also runs on the installer stick."""

import json
import os
import re
import textwrap
import time

WIDTH = 78
KINDS = {       # heading, what it means for the person, colours
    "wait": ("PLEASE WAIT", "Nothing to do. This goes on by itself.", "1;37;44"),
    "act": ("YOUR TURN", "This goes on once you have done that.", "30;43"),
    "broken": ("SOMETHING BROKE", "This doesn't go on by itself.", "1;37;41"),
    "partly": ("READY, BUT SOMETHING IS MISSING", "You can use the machine. Part of it isn't there yet.", "30;43"),
    "ready": ("READY", "The setup is finished.", "30;42"),
}
STICK, MACHINE = "the USB installer", "an installed machine"

# code: (where, kind, title, what the person reads, what the agent does)
CODES = {
    "TH-10": (STICK, "wait", "Starting the installer", "", "Nothing. If it stays for minutes, the stick is slow or damaged."),
    "TH-11": (STICK, "act", "The questions on this screen",
              "Answer them with the keyboard. Nothing is erased before you type ERASE at the end.",
              "Help with the answers. For an installation without questions, make the stick with answers (docs/usb-stick.md)."),
    "TH-12": (STICK, "act", "No internet yet",
              "Plug in a network cable, try another USB Wi-Fi adapter or turn on the phone hotspot saved on the stick. "
              "The installer keeps trying.",
              "Check the router and the adapter. A wrong password looks the same. Make the stick again with the right password, "
              "or use a cable."),
    "TH-13": (STICK, "act", "No drive to install on",
              "This computer has no built-in SATA or NVMe drive of 60 GB or more. Put one in, or check its cables.",
              "USB drives never count. A drive that is there but not listed: check the SATA mode in the firmware (AHCI, not RAID)."),
    "TH-14": (STICK, "act", "Which drive may be erased?",
              "No eligible drive was verified blank, so none is erased without you. Pick one with the keyboard, or make the stick again "
              "for one of the drives below.",
              "Show the person the list, let them choose, then make the stick again with --drive and the end of that drive's "
              "serial number. Never choose for them."),
    "TH-15": (STICK, "wait", "About to erase a drive",
              "Everything on the drive below will be deleted in {seconds} seconds. To stop it, switch the computer off now.",
              "Nothing, unless this is the wrong drive: then the computer has to be switched off now."),
    "TH-16": (STICK, "act", "Started the old way",
              "Restart, open the boot menu (often F12, F9 or Esc) and pick the entry for this USB stick that says UEFI. If there is "
              "none, turn UEFI on and Legacy or CSM off in the computer's setup (often F2, F10 or Del).",
              "The computer started the stick through legacy BIOS; treehouse needs UEFI."),
    "TH-17": (STICK, "act", "The planned drive isn't here",
              "This stick was made to erase one certain drive, and this computer doesn't have it. No other drive is touched. Put "
              "that drive in, or make the stick again.",
              "The answers name a drive (docs/usb-stick.md, --drive). Compare it with the drives on this screen; is it the right "
              "computer?"),
    "TH-18": (STICK, "wait", "Signing in to Tailscale", "", "Nothing. If it ends in TH-31, the key on the stick can't be used."),
    "TH-19": (STICK, "act", "A drive holds a copy of a treehouse system",
              "The drive below can't start by itself, but it may be the only copy of somebody's machine, so nothing is erased. Take "
              "that drive out, then start the computer again.",
              "A data or backup drive with a treehouse system's files on it, without a boot partition. Ask whose it is before anything else."),
    "TH-20": (STICK, "wait", "Preparing the drive", "", "Nothing."),
    "TH-21": (STICK, "wait", "Downloading and installing",
              "Several GB are downloaded. How long that takes depends on your internet connection.",
              "Nothing while the amount written keeps growing. If it stands still for 15 minutes, check the internet connection."),
    "TH-22": (STICK, "wait", "Finishing the installation", "", "Nothing."),
    "TH-23": (STICK, "wait", "Installed. Restarting into the new machine",
              "The restart is part of the installation. You can take the USB stick out now.",
              "Nothing. After the restart the machine's own screen goes on (codes from TH-50)."),
    "TH-24": (STICK, "wait", "Starting the treehouse machine on this computer",
              "This computer already has treehouse, so nothing is installed or erased. It restarts from its own drive now. You "
              "can take the USB stick out.",
              "Nothing. To install again on purpose, use a stick without answers and choose the drive on the screen."),
    "TH-25": (STICK, "act", "Take the USB stick out",
              "This computer already has treehouse, but it keeps starting from the USB stick. Take the stick out, then switch "
              "the computer off and on.",
              "The firmware ignores a one-time start from another drive. Without the stick it starts normally; put the built-in "
              "drive before USB in the firmware's boot order."),
    "TH-26": (STICK, "wait", "That didn't work. Trying again",
              "Try {next} of {tries} starts in a minute.",
              "Nothing yet. The last screen names the cause if all tries fail."),
    "TH-27": (STICK, "wait", "Checking for a blank drive",
              "Read {percent}% of the drive. Checking the whole drive can take hours. The installer checks again before erasing.",
              "Let the check finish. A plan naming the exact drive skips this check only with permission to erase it."),
    "TH-28": (STICK, "act", "Installed, but the USB stick may still hold your answers",
              "Take the stick out and keep it private. The computer restarts in a minute.",
              "The installer could not verify removal of the answers. Keep the stick private and erase it before reuse. "
              "If it leaves your control, replace the Wi-Fi password and revoke any unused keys and codes."),
    "TH-30": (STICK, "broken", "The answers on this stick can't be used", "Make the stick again.",
              "The answers are damaged or incomplete. treehouse-stick checks them all, so make the stick again with it."),
    "TH-31": (STICK, "broken", "Tailscale didn't accept the key", "Make the stick again with a new one-time key.",
              "The key on the stick was used before, has expired or was revoked. A new one: docs/usb-stick.md."),
    "TH-32": (STICK, "broken", "The machines to join weren't found",
              "The stick names other treehouse machines, and Tailscale doesn't know them.",
              "Check the names given with --join and --others against Tailscale's list of machines, then make the stick again."),
    "TH-33": (STICK, "broken", "The drives changed",
              "The drive that was picked is gone, or can't be told apart from another one.",
              "The same drive (model, size, serial number) has to be there right before it is erased. Start again with only the "
              "drive that should be erased plugged in."),
    "TH-34": (STICK, "broken", "The drive can't be prepared", "The drive may be broken, locked or still in use.",
              "Partitioning or formatting failed. Try another drive, or check this one (smartctl) from the installer's prompt."),
    "TH-35": (STICK, "broken", "The download failed", "Check the internet connection, then start the computer again.",
              "The treehouse release couldn't be looked up or downloaded from GitHub or NixOS's cache."),
    "TH-36": (STICK, "broken", "The installation failed", "Start the computer again to try once more.",
              "nixos-install stopped with an error; the last lines are in /run/treehouse/install.log on the stick's system. "
              "Report it if a second try ends the same way."),
    "TH-37": (STICK, "broken", "The installation is incomplete", "Start the computer again to try once more.",
              "A part the first start needs isn't on the drive; /run/treehouse/install.log names it. Report it."),
    "TH-38": (STICK, "broken", "The chosen app could not be loaded",
              "Check the internet connection. Ask your agent to check the app version before trying again.",
              "Check the pinned flake and its default module or package. Omit the app to use T3."),
    "TH-39": (STICK, "broken", "The installer stopped", "Start the computer again to try once more.",
              "An unexpected error; /run/treehouse/install.log has it. Report it."),
    "TH-50": (MACHINE, "wait", "Setting up", "", "Nothing for the first 15 minutes. Then: journalctl -b -u treehouse-setup"),
    "TH-51": (MACHINE, "wait", "Downloading the coding agents",
              "The machine can already be used. The coding agents and their tools are still on their way.",
              "Nothing. Progress: journalctl -fu treehouse-tools-first"),
    "TH-52": (MACHINE, "act", "Sign this machine in to Tailscale",
              "Scan this code with your phone, or open the link on another device, and approve.",
              "The person signs in; there is no other way in for now but SSH on the home network. The link works once."),
    "TH-53": (MACHINE, "act", "No internet",
              "Plug in a network cable, try another USB Wi-Fi adapter or turn on your saved phone hotspot. Setup resumes by itself.",
              "The machine has no working way to the internet. Wi-Fi: /etc/sharedbox/wifi/wpa_supplicant.conf"),
    "TH-54": (MACHINE, "wait", "Restarting by itself", "{why}",
              "Nothing. If it does this more than 3 times in a row, look at the health gate: journalctl -b -1 -u "
              "treehouse-health-gate"),
    "TH-56": (MACHINE, "act", "Signed out of Tailscale",
              "This machine was signed in before. Your other devices can't reach it over Tailscale. Ask your agent.",
              "Over SSH on the home network: sudo tailscale up. If the key expired, turn key expiry off for this machine."),
    "TH-60": (MACHINE, "ready", "Everything is set up",
              "Open {address} on your phone or laptop. {next}", "Nothing."),
    "TH-61": (MACHINE, "partly", "Not everything was downloaded", "Missing: {missing}. {again}",
              "journalctl -u treehouse-tools-first, then: sudo sharedbox-tools install"),
    "TH-62": (MACHINE, "partly", "An update didn't start",
              "The machine runs the version before it. Everything else works.",
              "The newest installed version didn't start, so the last good one runs: journalctl -b -1, treehouse-switch status"),
    "TH-70": (MACHINE, "broken", "The setup didn't finish", "Send a photo of this screen to your agent.",
              "journalctl -b -u treehouse-setup shows why; systemctl restart treehouse-setup tries again."),
    "TH-71": (MACHINE, "broken", "The dashboard doesn't answer", "Send a photo of this screen to your agent.",
              "systemctl status sharedbox-web; journalctl -b -u sharedbox-web"),
}

# why a machine restarts by itself: the program names the reason, the screen has the sentence
RESTARTS = {
    "health-gate": "This version of the system couldn't be reached over the network. After 3 tries the version before it comes "
                   "back.",
    "deadline": "The start took too long.",
    "net-guard": "The network has been down for a long time, and a restart is the last thing left to try.",
    "updates": "An update needs a restart, planned for {at}.",
    "scheduled": "The regular restart, planned for {at}.",
    "other": "A restart is planned for {at}.",
}


def make(code, erased=None, data=None, since=None, now=None, steps=None):
    """The state as data. erased: None (nothing was), or the drive that was, in words."""
    now = int(now or time.time())
    return {"v": 1, "code": code, "kind": CODES[code][1], "erased": erased, "data": data or {}, "steps": steps or [],
            "since": int(since or now), "updated": now}


class _Named(dict):
    def __missing__(self, key):     # a value that wasn't given is left out, never shown as {name}
        return ""


def plain(value):
    """One value on one line: control characters and escape sequences can't move the cursor or change colours."""
    return re.sub(r"[^\x20-\x7e\u00a0-\u024f]", "", str(value))[:200]


def sentence(state):
    text = CODES[state["code"]][3].format_map(_Named({k: plain(v) for k, v in state["data"].items()}))
    return " ".join(text.split())


def clock(ts):
    return time.strftime("%H:%M %Z", time.localtime(ts))


def render(state, qr="", colour=True):
    """The screen as text. qr: a code to scan, already drawn."""
    where, kind, title, _text, _agent = CODES[state["code"]]
    head, meaning, col = KINDS[kind]
    bar = f"  {head}".ljust(WIDTH - 14) + f"code {state['code']}  "
    out = [f"\033[{col}m{bar.ljust(WIDTH)}\033[0m" if colour else bar.rstrip()]

    def para(text, bold=False):
        for ln in textwrap.wrap(text, WIDTH - 4):
            out.append("  " + (f"\033[1m{ln}\033[0m" if bold and colour else ln))
    if qr:      # a small screen has 25 lines, and the code to scan needs most of them
        para(title, bold=True)
        para(sentence(state))
        out.extend(qr.strip("\n").split("\n"))
        para(plain(state["data"].get("link", "")))
        return "\n".join(out) + "\n"
    out.append("")
    para(title, bold=True)
    if sentence(state):
        para(sentence(state))
    out.append("")
    if where == STICK:
        para(f"ERASED: {plain(state['erased'])}. No other drive was touched." if state["erased"] else
             "Nothing has been erased.")
        for d in state["data"].get("drives", [])[:8]:
            para(plain(d))
    for name, how in state["steps"]:
        out.append(f"  {('[' + how + ']').ljust(11)} {plain(name)}")
    if state["data"].get("written"):
        para(f"Written so far: {plain(state['data']['written'])}")
    if out[-1]:
        out.append("")
    para(meaning)
    para(f"Since {clock(state['since'])}, last look {clock(state['updated'])}. Your agent can read a photo of this screen.")
    return "\n".join(out) + "\n"


def write(state, path):
    """Next to the screen, for programs. Readable by everyone: it holds what the screen shows."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{os.getpid()}.new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o644)
        json.dump(state, f)
    os.replace(tmp, path)


def read(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) and d.get("code") in CODES else None
    except (OSError, ValueError):
        return None


def document():
    """docs/screen-codes.md"""
    out = ["# The codes on a treehouse screen", "",
           "Generated from `CODES` in lib/sbconsole.py by tests/screen_codes_doc.py.", "",
           "The USB installer and a new machine's login screen always show one state with a fixed code. A person sends a photo of the",
           "screen (nothing private is on it); you look the code up here. On the machine itself `treehouse-screen --json` prints the",
           "same state as data, and the installer keeps its own in `/run/treehouse/installer.json`.", "",
           "| Kind | Heading | Meaning |", "|---|---|---|"]
    out += [f"| {k} | {head} | {meaning} |" for k, (head, meaning, _c) in KINDS.items()]
    for where in (STICK, MACHINE):
        out += ["", f"## On {where}", "", "| Code | Kind | The screen says | What you do |", "|---|---|---|---|"]
        for code, (w, kind, title, text, agent) in CODES.items():
            if w == where:
                out.append(f"| {code} | {kind} | **{title}.** {re.sub(r'{(\w+)}', r'(\1)', text)} | {agent} |")
    out += ["", "A machine that restarts by itself says why first:", ""]
    out += [f"- `{k}`: {re.sub(r'{(\w+)}', r'(\1)', v)}" for k, v in RESTARTS.items()]
    return "\n".join(out) + "\n"
