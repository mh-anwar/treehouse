"""The owner's machines: power, records, laptop, tune."""

import argparse
import json
import os
import socket
import sys
import time

import sbcommon as sb
import sbrunning
from sbboxcore import CFG, HOME, ME
from sbboxask import admin_request
from sbboxshell import tune_shell


def power_owner_only(what):
    if ME.pw_name not in sb.admin_users(CFG):
        sys.exit(f"box {what}: only the owner can turn machines on and off.")


def power_is_online(name):
    """Does Tailscale see this machine (a name in BOXES) online now?"""
    ip = sb.boxes(CFG).get(name)
    st = sb.tailscale_status() or {}
    return bool(ip) and any(p.get("Online") and ip in (p.get("TailscaleIPs") or ())
                            for p in (st.get("Peer") or {}).values())


def cmd_power(a):
    """`box power`: every machine, on or off, and whether it can be turned on over the network."""
    power_owner_only("power")
    res = admin_request({"action": "power", "op": "list"}, 60)
    if a.json or not res.get("ok"):
        print(json.dumps(res)) if a.json else sys.exit(res.get("error") or "that didn't work")
        return
    for m in res.get("machines") or []:
        state = "on" if m["online"] else ("off (turned off on purpose)" if m.get("held") else "off")
        tags = [t for t, on in (("this machine", m["here"]), ("main machine", m["hub"])) if on]
        if m["can_wake"] and m["senders"]:
            wake = "can be turned on from " + ", ".join(m["senders"])
        elif m["can_wake"]:
            wake = "no machine that's on shares its network, so only its power button turns it on"
        else:
            wake = f"can't be turned on over the network: {m['wake_why'] or 'it never reported its network card'}"
        print(f"{m['name']}: {state}" + (f" ({', '.join(tags)})" if tags else "") + f". {wake[:1].upper() + wake[1:]}.")
    print("\nbox wake NAME turns one on; box shutdown NAME turns one off (it shows what runs there first).")


def cmd_wake(a):
    """`box wake NAME`: send it the wake signal (from a machine on its network), then wait until it's back."""
    power_owner_only("wake")
    res = admin_request({"action": "power", "op": "wake", "box": a.name}, 90)
    if not res.get("ok"):
        if a.json:
            print(json.dumps(res))
            sys.exit(1)
        sys.exit(res.get("error") or "that didn't work")
    if res.get("online") or a.no_wait:
        print(json.dumps(res) if a.json else res.get("message"))
        return
    if not a.json:
        print(res.get("message") + f" Waiting up to {a.wait // 60} min for it to come back...", flush=True)
    t0 = time.time()
    while time.time() - t0 < a.wait:
        time.sleep(5)
        if power_is_online(a.name):
            took = int(time.time() - t0)
            msg = f"{a.name} is on (answered after {took // 60} min {took % 60} s)."
            print(json.dumps(dict(res, online=True, after_s=took, message=msg)) if a.json else msg)
            return
    msg = (f"{a.name} hasn't come back after {a.wait // 60} min. It may need Wake-on-LAN allowed in its BIOS, a "
           "cable in its wired port, or its power button.")
    if a.json:
        print(json.dumps(dict(res, ok=False, online=False, error=msg)))
        sys.exit(1)
    sys.exit(msg)


def cmd_maintenance(a):
    """`box maintenance [on [--hours N] [--why W] | off]`: planned work on this machine (reinstall, another OS,
    hardware). The other machines don't alert about it, wake it, repair it or wait for it until it's back and up for a
    while, or the mark runs out."""
    if a.op in ("on", "off"):
        power_owner_only("maintenance")
    req = {"action": "maintenance", "op": a.op or "status", "machine": a.machine or ""}
    if a.op == "on":
        req.update(hours=a.hours or 0, why=a.why or "")
    res = admin_request(req, 120)
    if a.json:
        print(json.dumps(res))
        sys.exit(0 if res.get("ok") else 1)
    if not res.get("ok"):
        sys.exit(res.get("error") or "that didn't work")
    print(res.get("message") or "")


def cmd_shutdown(a):
    """`box shutdown NAME`: show what runs there for every account and the warnings, ask, then turn it off cleanly."""
    power_owner_only("shutdown")
    st = admin_request({"action": "power", "op": "status", "box": a.name}, 60)
    if not st.get("ok"):
        sys.exit(st.get("error") or "that didn't work")
    accts = st.get("accounts") or []
    if a.json and not a.yes:
        print(json.dumps(st))
        return
    if not a.json:
        if accts:
            print(f"Running on {a.name} now:")
            for ac in accts:
                items = ", ".join(f"{sbrunning.KIND_LABEL.get(i['kind'], i['kind']).lower()} {i['name']}"
                                  for i in ac["items"])
                print(f"  {ac['user']}: {items}" + (f" and {ac['more']} more" if ac.get("more") else ""))
        else:
            print(f"Nothing of anyone's is running on {a.name} now.")
        for b in st.get("busy") or []:
            print(f"Warning: {b} is running there; wait for it to finish if you can.")
        for w in st.get("warnings") or []:
            print(f"Warning: {w}")
    if not a.yes:
        if not sys.stdin.isatty():
            sys.exit(f"Nothing was turned off. Show the person the list above; with their yes, run: "
                     f"box shutdown {a.name} --yes")
        if input(f"Turn off {a.name}? Type its name to confirm: ").strip().lower() != a.name:
            sys.exit("Nothing was turned off.")
    res = admin_request({"action": "power", "op": "off", "box": a.name, "force": bool(a.force)}, 90)
    if a.json:
        print(json.dumps(dict(res, running=accts, warnings=st.get("warnings") or [])))
        sys.exit(0 if res.get("ok") else 1)
    if not res.get("ok"):
        if res.get("unconfirmed"):
            sys.exit(f"{res.get('error')} To turn it off anyway: box shutdown {a.name} --yes --force")
        sys.exit(res.get("error") or "that didn't work")
    print(res.get("message") + f" Turn it on again with: box wake {a.name}")


def machines_roles(a):
    """After `box boxes`/`box machines` (the owner only): which machine is the main one, and any disagreement."""
    if ME.pw_name not in sb.admin_users(CFG) or len(sb.boxes(CFG)) < 2:
        return
    try:
        res = admin_request({"action": "machines", "op": "list"}, 10)
    except SystemExit:
        return
    if not res.get("ok"):
        return
    mains = [m["name"] for m in res.get("machines") or [] if m.get("main")]
    print("main machine: " + (", ".join(mains) or "none known") + ". box machines main NAME moves that role "
          "(box help machines).")
    for k in ("warning", "pending", "notes"):
        if res.get(k):
            print(res[k])


HANDOVER_FOLLOW_S = 660  # above the hand-over's worst case (checks 30 s + lock 90 s + ask 45 s + follow 260 s)


# ---------- machine records (lib/sbrecord.py): `box record`, `box laptop` ----------

def record_doc():
    """This account's view of every machine's record (root's fed-sync writes it every 5 minutes), or exit."""
    import sbrecord
    doc = sb.read_json(sbrecord.view_path(sb.STATE_DIR, ME.pw_name), None)
    if not isinstance(doc, dict) or not doc.get("machines"):
        sys.exit("No machine records here yet: they're written every 5 minutes once treehouse is up to date on this "
                 "machine. Try again in a few minutes.")
    return sbrecord.with_heard(doc, sb.read_json(sbrecord.heard_path(sb.STATE_DIR), None))


def cmd_record(a):
    """`box record [NAME|all|laptops] [--json]`: everything known about each machine, even one that's down."""
    import sbrecord
    doc = record_doc()
    names = sorted(doc["machines"])
    what = (a.name or "").lower()
    if a.json:
        print(json.dumps(doc if what in ("", "all") else
                         {"laptops": sbrecord.laptops_of(doc)} if what == "laptops" else
                         doc["machines"].get(what) or {}, indent=2))
        return
    if not what:
        print("Machines and laptops (box record NAME for everything about one; box record all for all of it):")
        print(sbrecord.summary(doc))
        for n in sorted(set(sb.boxes(CFG)) - set(names)):
            print(f"- {n}: no record yet (it sends one every 5 minutes once its treehouse is up to date)")
        down = [n for n in names if not doc["machines"][n].get("here")
                and time.time() - (doc["machines"][n].get("ts") or 0) > sbrecord.STALE_S]
        for n in down:
            print("\n" + sbrecord.render(doc, n))
        return
    if what == "laptops":
        laps = sbrecord.laptops_of(doc)
        print("\n\n".join(sbrecord.render_laptop(lp) for lp in laps) if laps else
              "No laptop has reported yet. To add one: box laptop setup (a prompt for the laptop's own agent).")
        return
    if what == "all":
        parts = [sbrecord.render(doc, n) for n in names]
        parts += [sbrecord.render_laptop(lp) for lp in sbrecord.laptops_of(doc)]
        print(f"treehouse machine records, as {doc.get('here')} knew them on "
              f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(doc.get('ts') or 0))}\n\n" + "\n\n".join(parts))
        return
    if what not in doc["machines"]:
        laps = [lp for lp in sbrecord.laptops_of(doc) if lp["name"].lower() == what]
        if laps:
            print("\n\n".join(sbrecord.render_laptop(lp) for lp in laps))
            return
        sys.exit(f"No record of {what}. Known: " + ", ".join(names))
    print(sbrecord.render(doc, what))


def laptop_hosts():
    """[(name, "account@ip")] for every machine this account is on, this one first."""
    import sbrecord
    doc = sb.read_json(sbrecord.view_path(sb.STATE_DIR, ME.pw_name), {}) or {}
    boxes = sb.boxes(CFG)
    here = doc.get("here") or next(iter(boxes), "")
    out = []
    for n in sorted(set(boxes) | set(doc.get("machines") or {}), key=lambda n: (n != here, n)):
        ip = boxes.get(n) or ((((doc.get("machines") or {}).get(n) or {}).get("record") or {}).get("about") or {}).get("tailscale_ip")
        if ip:
            out.append((n, f"{ME.pw_name}@{ip}"))
    if not out:
        ip = sb.tailscale_ip4()
        if ip:
            out.append((socket.gethostname().split(".")[0], f"{ME.pw_name}@{ip}"))
    return out


LAPTOP_PROMPT = """Set up this computer (a laptop of {user}'s) with treehouse: it reports itself to their treehouse
machines, keeps a copy of every machine's record (so they have it even when every machine is down), and keeps its
own agent history searchable forever, like the machines do. Do it all yourself; first tell the person in two lines
what you'll set up and go ahead once they say yes. Don't change anything else on the laptop.

1. Check that SSH reaches one of these (in order): {hosts}.
   Try `ssh -o BatchMode=yes -o ConnectTimeout=10 HOST box record` for each. If none works, set up SSH first:
   {connect}
   and use `ssh treehouse` as HOST if that's what it set up. Note every HOST that works.
2. Collect this laptop's facts into a JSON object, without any secret (no passwords, keys, tokens or Wi-Fi
   passwords), leaving out what you can't find: name (its short hostname, lowercase), os (name and version), model,
   serial, firmware (BIOS/UEFI version), cpu, ram, disk (size and free), disk_health (SMART or the OS's own drive
   check, if it's quick: never a full disk scan), encryption (BitLocker / FileVault / LUKS: on or off), battery
   (health and cycle count), tailscale_ip and tailscale_name (`tailscale ip -4`, `tailscale status --self`), user
   (the account), agents (the coding agents installed), ssh (which HOSTs worked), backup (what backs this laptop
   up, if anything), notes (anything else that matters to rebuild it). Each value is one short line of text.
   Send it: `ssh HOST box laptop report < laptop.json` (one HOST is enough; the machines share it).
3. Save the records here: `ssh HOST box record all > RECORDS/treehouse-records.md` and
   `ssh HOST box record all --json > RECORDS/treehouse-records.json`, where RECORDS is a folder in the person's
   home (~/treehouse on macOS and Linux, %USERPROFILE%\\treehouse on Windows). Write to a temporary file first and
   only replace the old copy when the command worked, so a failed run never empties it.
4. Agent history (needs Python 3.11 or newer; install it if it's missing and the person agrees):
   `ssh HOST box me kit > ~/me/sbme.py` (make ~/me first, private to the person: chmod 700 on macOS/Linux), then
   `python3 ~/me/sbme.py ingest --box NAME` (NAME as in step 2). It indexes this laptop's Claude Code, Codex and T3
   sessions into ~/me/agents.db (SQLite, same tables as on the machines) and sets those agents to keep their
   transcripts instead of deleting them after 30 days. The first run can take a while; it stops after 10 minutes
   and the next run carries on. Then `python3 ~/me/sbme.py push --box NAME HOST1 HOST2 ...` with every HOST that
   works: `box me search` on those machines then finds this laptop's sessions too. Search here with
   `python3 ~/me/sbme.py search WORDS`. Never copy the history anywhere else.
5. Make steps 2-4 run by themselves once a day and at sign-in, at low priority (cron or a systemd user timer on
   Linux, launchd on macOS, Task Scheduler on Windows), trying each HOST in turn for steps 2-3. Keep the script in
   RECORDS. Refresh ~/me/sbme.py with `box me kit` in the same job (only when the download worked).
6. Tell the person in two or three plain lines what was set up, where the copy of the records is
   (RECORDS/treehouse-records.md) and that their laptop's agent history is searchable on every machine.
"""


def cmd_laptop(a):
    """`box laptop report|setup|list`: laptops in the machine records (lib/sbrecord.py)."""
    import sbrecord
    if a.op == "setup":
        hosts = laptop_hosts()
        site = sb.public_url(CFG)
        connect = (f"open {site}/_box/connect.md and follow it." if site else
                   "the laptop needs Tailscale signed in to the same tailnet and its SSH key in this account's "
                   "~/.ssh/authorized_keys (the person gives you the key; `box ssh-key add < key.pub` adds it).")
        print(LAPTOP_PROMPT.format(user=ME.pw_name, connect=connect,
                                   hosts=", ".join(h for _, h in hosts) or "this machine"))
        return
    if a.op == "list":
        return cmd_record(argparse.Namespace(name="laptops", json=a.json))
    raw = sys.stdin.read(sbrecord.MAX_LAPTOP_BYTES + 1)
    if len(raw) > sbrecord.MAX_LAPTOP_BYTES:
        sys.exit(f"box laptop report: too big (at most {sbrecord.MAX_LAPTOP_BYTES // 1024} KB of JSON)")
    try:
        lp = sbrecord.clean_laptop(json.loads(raw), time.time())
    except ValueError:
        lp = None
    if not lp:
        sys.exit("box laptop report: send one JSON object on stdin with at least a \"name\" (the laptop's short "
                 "hostname: letters, digits, . _ -). box laptop setup has the full prompt.")
    lp["ts"] = int(time.time())
    d = os.path.join(HOME, ".config", "treehouse", "laptops")
    os.makedirs(d, mode=0o700, exist_ok=True)
    have = sorted(f for f in os.listdir(d) if f.endswith(".json"))
    if f"{lp['name']}.json" not in have and len(have) >= sbrecord.MAX_LAPTOPS:
        sys.exit(f"box laptop report: already {sbrecord.MAX_LAPTOPS} laptops ({', '.join(f[:-5] for f in have)}); "
                 f"remove one first: rm {d}/NAME.json")
    sb.write_json(os.path.join(d, f"{lp['name']}.json"), lp, mode=0o600)
    if a.json:
        print(json.dumps({"ok": True, "laptop": lp}))
        return
    print(f"Saved {lp['name']}. Every machine has it within about 5 minutes (box record {lp['name']}).")


def machines_main(a):
    """`box machines main NAME`: hand the main role to NAME (says what moves, asks, then does it)."""
    if ME.pw_name not in sb.admin_users(CFG):
        sys.exit("box machines main: only the owner can change which machine is the main one.")
    if getattr(a, "abandon", False):
        req = {"action": "machines", "op": "abandon"}
        if a.force:  # only for a machine gone for good: name it and say yes to what it costs
            name = (a.key or "").lower()
            if not name:
                sys.exit("usage: box machines main NAME --abandon --force (the machine the hand-over went to)")
            lost = (f"This machine stays the main one without {name}'s word that it didn't take over. If {name} did, "
                    f"and comes back, this machine steps down then, and every account change made here meanwhile "
                    f"has to be redone on {name}. No new hand-over starts until {name} answers.")
            ov = admin_request({"action": "machines", "op": "list"}, 60)
            if name in (ov.get("watched") or []) and ov.get("waiting") != name:  # stop asking about an earlier one
                lost = (f"This machine stops asking {name} about the hand-over given up earlier. If {name} took over, "
                        "two machines will say they are the main one, the others follow neither, and nothing fixes "
                        "it automatically.")
            if not a.yes:
                if a.json or not sys.stdin.isatty():
                    sys.exit(f"Nothing changed. {lost} Tell the person; with their yes, run: box machines main "
                             f"{name} --abandon --force --yes")
                print(lost)
                if input(f"Give up the hand-over to {name}? Type its name to confirm: ").strip().lower() != name:
                    sys.exit("Nothing changed.")
            req.update(force=True, box=name)
        res = admin_request(req, 60)
        if a.json:
            print(json.dumps(res))
            sys.exit(0 if res.get("ok") else 1)
        if not res.get("ok"):
            sys.exit(res.get("error") or "that didn't work")
        print(res.get("message"))
        return
    if not a.key:
        sys.exit("usage: box machines main NAME  |  box machines main --abandon  |  box machines main NAME --abandon --force")
    name = a.key.lower()
    if not a.yes:
        if a.json or not sys.stdin.isatty():
            sys.exit(f"Nothing changed. Tell the person what this does (box help machines: {name} becomes the main "
                     "machine; friends' accounts, invites, group servers and shared skills move there; homes and the "
                     f"public site are moved by hand); with their yes, run: box machines main {name} --yes")
        print(f"{name} becomes the main machine: friends' accounts (with their emails), open invites, group servers "
              "and shared skills move there, and this machine becomes a secondary. Friends' home folders, group "
              "servers' folders and the public site are moved by hand afterwards (box help machines).")
        if input(f"Make {name} the main machine? Type its name to confirm: ").strip().lower() != name:
            sys.exit("Nothing changed.")
    res = admin_request({"action": "machines", "op": "main", "box": name, "force": bool(a.force)}, 60)
    if res.get("running"):  # the hand-over runs as its own job on this machine; follow it
        rid, deadline = res.get("run"), time.time() + HANDOVER_FOLLOW_S
        if not a.json:
            print(f"Moving the main role to {name}. This can take a few minutes.", flush=True)
        while res.get("running") and time.time() < deadline:
            time.sleep(3)
            res = admin_request({"action": "machines", "op": "main-status", "run": rid}, 60)
        if res.get("running"):
            res = {"ok": False, "error": f"The hand-over to {name} is still running. box machines shows when it is "
                                         "done."}
    if a.json:
        print(json.dumps(res))
        sys.exit(0 if res.get("ok") else 1)
    if not res.get("ok"):
        sys.exit(res.get("error") or "that didn't work")
    print(res.get("message"))
    for n in res.get("notes") or []:
        print("Note: " + sb.printable(n))


def cmd_tune_shell():
    ok, msg = tune_shell()
    if not ok:
        sys.exit("box tune shell: " + msg)
    print(msg)


def cmd_tune(a):
    """The machine's own efficiency (kernel, memory, disk, network): read-only report from sharedbox-tune.
    `box tune disable|enable NAME`: the owner's accounts switch a service from sharedbox-tune's fixed list."""
    if a.op == "shell":
        return cmd_tune_shell()
    if a.op:
        if a.op not in ("disable", "enable") or not a.unit:
            sys.exit("usage: box tune [--json]  |  box tune shell  |  box tune disable NAME  |  box tune enable NAME")
        if ME.pw_name not in sb.admin_users(CFG):
            sys.exit("box tune: only the owner's accounts can switch services. Suggest it to the owner.")
        res = admin_request({"action": "tune-service", "op": a.op, "unit": a.unit}, 180)
        if not isinstance(res, dict) or not res.get("ok"):
            sys.exit(f"box tune: {(res or {}).get('error') or 'failed'}")
        print(res.get("message", "done"))
        return
    os.execv(sys.executable, [sys.executable, "-I", os.path.join(sb.LIB_DIR, "sharedbox-tune"), "check"]
             + (["--json"] if a.json else []))
