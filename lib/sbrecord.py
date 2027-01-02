"""Machine records: everything needed about a machine on the day it doesn't come back (`box machines record`).

Each machine writes a record of itself: hardware and serial numbers, BIOS, every drive and partition with its
IDs and health, how it boots (and which drives its startup files wait for), its network cards and addresses, how
to get in, its role, where its backups go, every account's servers, the other devices on the tailnet (laptops,
phones) and the laptop reports people sent with `box laptop report`.

How it travels: the record is made once a day (RECORD_EVERY_HOURS), and at once when the machine changes
(change_key: a restart, a startup file or drive, its role, the machine list, a new or changed laptop report). Rosters (lib/sbfed.py) are readable
by every account on every machine, so root's fed-sync (every 5 minutes) puts only the friend-level copy (public_copy:
no serial numbers, card addresses, Wi-Fi name, fstab, devices or accounts) and the full record's digest into this
machine's signed roster. Root on each other machine fetches the full record only when that digest changes, with a
request signed by its own root-only roster key (sbpower op "record", the same channel as turning machines on and
off: checked signature, sender address, time and nonce; the answer goes only to root via sharedbox-web). So every
other machine keeps the last good copy of every full record, including the record of a machine that just went
down; when the full one can't be had, the friend-level copy from the roster stands in. Then it writes, under
STATE_DIR/records/:
  self.json         root 0600: this machine's full record (also in the regular backup)
  peers.json        root 0600: the other machines' full records as fetched ({name: {"sha", "record", "got"}})
  slow.json         root 0600: the slow facts (drive health, startup files), refreshed hourly or when they change
  usb-wifi.json     root 0600: time and digest of an unchanged USB Wi-Fi sample between full-record updates
  heard.json        0644: when each machine was last heard from ({"ts", "machines": {name: ts}}), every 5 minutes
  view-<user>.json  0640 root:<user's group>: what that account may read, for every machine:
                    {"v", "here", "ts", "machines": {name: {"ts", "here", "record"}}}; rewritten only when a
                    record in it changes (the times come from heard.json: with_heard)
                    The owner accounts get everything. A friend gets the machine itself (no serial numbers,
                    network card addresses, Wi-Fi name, fstab or other people's servers) plus their own servers
                    and laptops.
`box machines record [NAME]` prints a view as text, with the steps to bring the machine back worked out from its
facts; `box laptop report` stores a laptop's facts, and `box laptop setup` is the prompt for the laptop's agent,
which also keeps a copy of every record on the laptop (so they're there when every machine is down).

Pure logic plus small I/O helpers that take their inputs explicitly, so it's unit-testable. Stdlib only.
"""

import hashlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import time

import sbdistro

V = 1
REL = "records"
SLOW_EVERY = 3600
MAX_USB_WIFI = 12             # latest sightings per machine, in the full record only
MAX_LAPTOPS = 4               # per account
MAX_LAPTOP_BYTES = 16 << 10
MAX_RECORD_BYTES = 96 << 10   # a roster is at most 256 KiB (sbfed.MAX_BYTES)
STALE_S = 15 * 60             # rosters come every 5 minutes: three missed = not heard from
NAME_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
# owner-only facts: identify the hardware or the network beyond what a friend needs
PRIVATE_HW = ("serial", "board_serial", "uuid")
DMI = {"vendor": "sys_vendor", "model": "product_name", "version": "product_version", "serial": "product_serial",
       "uuid": "product_uuid", "board": "board_name", "board_vendor": "board_vendor", "board_serial": "board_serial",
       "bios_vendor": "bios_vendor", "bios_version": "bios_version", "bios_date": "bios_date",
       "chassis": "chassis_type"}
CHASSIS = {"3": "desktop", "4": "low-profile desktop", "6": "mini tower", "7": "tower", "8": "portable",
           "9": "laptop", "10": "notebook", "13": "all-in-one", "15": "space-saving", "16": "lunch box",
           "17": "server", "23": "rack server", "35": "mini PC"}
SKIP_FS = ("tmpfs", "devtmpfs", "overlay", "squashfs", "proc", "sysfs", "cgroup2", "devpts", "efivarfs",
           "fuse.portal", "nsfs", "autofs", "ramfs")


def clean(s, n=200):
    """One printable line (records come from other machines and from laptops; never trust layout)."""
    return "".join(c if c.isprintable() and c != "`" else " " for c in str(s if s is not None else ""))[:n].strip()


def _read(path, n=4096):
    try:
        with open(path, errors="replace") as f:
            return f.read(n).strip()
    except OSError:
        return ""


def _run(argv, timeout=20):
    rc, out = _run_rc(argv, timeout)
    return out if rc == 0 else ""


def _run_rc(argv, timeout=20):
    """(exit status, stdout); (-1, "") when it can't run."""
    if not shutil.which(argv[0]):
        return -1, ""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
        return r.returncode, r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def _json(text, default=None):
    try:
        return json.loads(text) if text else default
    except ValueError:
        return default


# ---------- facts (each takes its sources as arguments, so tests feed them) ----------

def os_release(text):
    out = {}
    for ln in (text or "").splitlines():
        k, _, v = ln.partition("=")
        out[k.strip()] = v.strip().strip('"')
    return out.get("PRETTY_NAME") or out.get("NAME") or ""


def hardware(dmi_dir="/sys/class/dmi/id", cpuinfo="", meminfo=""):
    hw = {}
    for k, f in DMI.items():
        v = clean(_read(os.path.join(dmi_dir, f), 256), 120)
        if v and v.lower() not in ("to be filled by o.e.m.", "default string", "not specified", "none",
                                   "system serial number", "system product name", "0"):
            hw[k] = v
    if hw.get("chassis"):
        hw["chassis"] = CHASSIS.get(hw["chassis"], hw["chassis"])
    m = re.search(r"^model name\s*:\s*(.+)$", cpuinfo or "", re.M)
    if m:
        hw["cpu"] = clean(re.sub(r"\s+", " ", m.group(1)), 120)
    hw["threads"] = len(re.findall(r"^processor\s*:", cpuinfo or "", re.M)) or None
    cores = {(p, c) for p, c in re.findall(r"^physical id\s*:\s*(\d+)\s*\ncore id\s*:\s*(\d+)", cpuinfo or "", re.M)}
    if not cores:  # field order differs between kernels: pair them per block
        for blk in (cpuinfo or "").split("\n\n"):
            p, c = re.search(r"physical id\s*:\s*(\d+)", blk), re.search(r"core id\s*:\s*(\d+)", blk)
            if p and c:
                cores.add((p.group(1), c.group(1)))
    hw["cores"] = len(cores) or None
    m = re.search(r"^MemTotal:\s*(\d+)\s*kB", meminfo or "", re.M)
    if m:
        hw["ram_bytes"] = int(m.group(1)) * 1024
    return {k: v for k, v in hw.items() if v not in (None, "")}


def drives(lsblk_json):
    """[{dev, model, serial, size, kind, parts: [{dev, fstype, uuid, label, size, mounts}]}] from
    `lsblk -J -b -o NAME,PATH,TYPE,SIZE,MODEL,SERIAL,TRAN,ROTA,FSTYPE,UUID,PARTUUID,LABEL,MOUNTPOINTS`."""
    d = _json(lsblk_json, {}) or {}
    out = []

    def part(p, depth=0):
        mounts = [m for m in (p.get("mountpoints") or [p.get("mountpoint")]) if m]
        row = {"dev": clean(p.get("path") or p.get("name"), 80), "type": clean(p.get("type"), 16),
               "fstype": clean(p.get("fstype"), 24), "uuid": clean(p.get("uuid"), 64),
               "label": clean(p.get("label"), 48), "size": int(p.get("size") or 0),
               "mounts": [clean(m, 120) for m in mounts][:6]}
        rows = [{k: v for k, v in row.items() if v not in ("", [], None)}]
        if depth < 3:
            for c in p.get("children") or []:
                rows += part(c, depth + 1)
        return rows

    for dev in d.get("blockdevices") or []:
        if dev.get("type") != "disk" or str(dev.get("name") or "").startswith(("loop", "zram", "ram", "sr")):
            continue
        tran, rota = str(dev.get("tran") or "").lower(), dev.get("rota")
        kind = "NVMe" if tran == "nvme" or "nvme" in str(dev.get("name")) else \
            "USB" if tran == "usb" else ("hard disk" if rota in (True, "1", 1) else "SSD")
        parts = []
        for c in dev.get("children") or []:
            parts += part(c)
        own = part(dev)[0]
        out.append({"dev": clean(dev.get("path") or "/dev/" + str(dev.get("name")), 80),
                    "model": clean(dev.get("model"), 80), "serial": clean(dev.get("serial"), 64),
                    "size": int(dev.get("size") or 0), "kind": kind,
                    **({"fstype": own["fstype"], "uuid": own.get("uuid", ""), "mounts": own.get("mounts", [])}
                       if own.get("fstype") else {}),
                    "unused": "pttype" in dev and not (parts or own.get("fstype") or own.get("mounts") or dev.get("pttype")),
                    "parts": parts[:24]})
    return out[:16]


def smart(dev, out_text):
    """{health, wear, hours, errors} from `smartctl -H -A DEV` text, or {} when there's nothing."""
    r = {}
    h = re.search(r"(?:overall-health self-assessment test result|SMART Health Status):\s*(\S+)", out_text or "")
    if h:
        r["health"] = h.group(1)
    for key, pat in (("wear", r"Percentage Used:\s+(\d+)%"), ("hours", r"Power On Hours:\s+([\d,]+)"),
                     ("hours", r"Power_On_Hours\s+\S+\s+\d+\s+\d+\s+\d+\s+\S+\s+\S+\s+\S+\s+(\d+)"),
                     ("media_errors", r"Media and Data Integrity Errors:\s+([\d,]+)"),
                     ("pending", r"Current_Pending_Sector(?:\s+\S+){7}\s+(\d+)"),
                     ("uncorrectable", r"Offline_Uncorrectable(?:\s+\S+){7}\s+(\d+)"),
                     ("reallocated", r"Reallocated_Sector_Ct\s+\S+\s+\d+\s+\d+\s+\d+\s+\S+\s+\S+\s+\S+\s+(\d+)")):
        m = re.search(pat, out_text or "")
        if m and key not in r:
            r[key] = int(m.group(1).replace(",", ""))
    return r


def initrd_waits(listing):
    """Drive UUIDs a dracut startup file waits for (its devexists-…by-uuid hooks), from `lsinitrd FILE`."""
    found = re.findall(r"devexists-[^\s]*?by-uuid\\x2f([0-9A-Fa-f-]+)\.sh", listing or "")
    return sorted(set(found))


def fstab(text):
    rows = []
    for ln in (text or "").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        p = ln.split()
        if len(p) >= 3:
            rows.append({"what": clean(p[0], 120), "where": clean(p[1], 120), "fstype": clean(p[2], 24),
                         "options": clean(p[3] if len(p) > 3 else "", 120)})
    return rows[:40]


def grub_cmdline(text):
    out = {}
    for k in ("GRUB_CMDLINE_LINUX", "GRUB_CMDLINE_LINUX_DEFAULT", "GRUB_DEFAULT", "GRUB_TIMEOUT",
              "GRUB_RECORDFAIL_TIMEOUT"):
        m = re.search(rf"^{k}=(.*)$", text or "", re.M)
        if m:
            out[k.removeprefix("GRUB_").lower()] = clean(m.group(1).strip().strip('"\''), 300)
    return out


def interfaces(ip_json, sys_net="/sys/class/net"):
    """[{name, kind, mac, state, ipv4, ipv6}] for real network cards (not loopback, containers, bridges)."""
    out = []
    for link in _json(ip_json, []) or []:
        n = str(link.get("ifname") or "")
        if not n or n == "lo" or n.startswith(("docker", "br-", "veth", "virbr", "vnet", "cni", "flannel")):
            continue
        if n.startswith("tailscale"):
            kind = "Tailscale"
        elif os.path.isdir(os.path.join(sys_net, n, "wireless")) or n.startswith(("wl", "wlan")):
            kind = "Wi-Fi"
        elif os.path.exists(os.path.join(sys_net, n, "device")) or n.startswith(("en", "eth")):
            kind = "cable"
        else:
            kind = "other"
        v4 = [f"{a.get('local')}/{a.get('prefixlen')}" for a in link.get("addr_info") or [] if a.get("family") == "inet"]
        v6 = [f"{a.get('local')}/{a.get('prefixlen')}" for a in link.get("addr_info") or []
              if a.get("family") == "inet6" and a.get("scope") == "global"]
        out.append({"name": clean(n, 20), "kind": kind, "mac": clean(link.get("address"), 20).lower(),
                    "state": clean(link.get("operstate"), 12).lower(), "ipv4": v4[:4], "ipv6": v6[:2]})
    return out[:12]


def _permanent_mac(mac):
    """Only a globally assigned unicast card address can distinguish sticks of the same model."""
    return (isinstance(mac, str) and re.fullmatch(r"(?:[0-9a-f]{2}:){5}[0-9a-f]{2}", mac)
            and mac != "00:00:00:00:00:00" and not int(mac[:2], 16) & 3)


def usb_wifi(sys_net="/sys/class/net"):
    """USB Wi-Fi models and permanent addresses, even when down. Never enumerate the USB bus."""
    try:
        names = sorted(os.listdir(sys_net))
    except OSError:
        return None
    found = set()
    for name in names:
        path = os.path.join(sys_net, name)
        if not any(os.path.isdir(os.path.join(path, d)) for d in ("wireless", "phy80211")):
            continue
        # Like sharedbox-netguard's usb_of: device points at a USB interface, one level below the stick.
        dev = os.path.realpath(os.path.join(path, "device"))
        if not re.search(r"/\d+-[\d.]+:\d+\.\d+$", dev):
            continue
        model = ":".join(_read(os.path.join(os.path.dirname(dev), k), 16).lower()
                         for k in ("idVendor", "idProduct"))
        if not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", model):
            continue
        mac = _read(os.path.join(path, "phy80211", "macaddress"), 32).lower()
        if not mac and _read(os.path.join(path, "addr_assign_type"), 8) == "0":
            mac = _read(os.path.join(path, "address"), 32).lower()
        found.add((model, mac if _permanent_mac(mac) else ""))
        if len(found) == MAX_USB_WIFI:
            break
    return found


def usb_wifi_history(saved, found=None, now=None):
    """Bound and validate an old or peer record. Only local observations can advance the clock.
    A new attachment is published at once. While unchanged, checkpoint hourly so every other
    machine needn't fetch a full record on every sync. Missing hardware never gains a newer time."""
    now = int(time.time() if now is None else now)
    entries = {}
    for row in saved[:MAX_USB_WIFI * 2] if isinstance(saved, list) else ():
        if not isinstance(row, dict):
            continue
        model, mac, ts = row.get("usb"), row.get("mac", ""), row.get("last_seen")
        if not isinstance(model, str) or not re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", model) or \
                (mac != "" and not _permanent_mac(mac)) or type(ts) is not int or not 0 < ts <= now:
            continue
        key = (model, mac)
        if ts > entries.get(key, {}).get("last_seen", 0):
            entries[key] = {"usb": model, "mac": mac, "last_seen": ts, "in_sample": row.get("in_sample") is True}
    if found is not None:
        changed = found != {key for key, item in entries.items() if item["in_sample"]}
        for key, item in entries.items():
            if key not in found:
                item["in_sample"] = False
        for model, mac in found:
            old = entries.get((model, mac))
            if changed or not old or now - old["last_seen"] >= SLOW_EVERY:
                entries[model, mac] = {"usb": model, "mac": mac, "last_seen": now, "in_sample": True}
    return sorted(entries.values(), key=lambda x: (-x["last_seen"], x["usb"], x["mac"]))[:MAX_USB_WIFI]


def remember_drives(rec, saved):
    """Retain only the last positive observation of a removed drive. Never copy partitions or labels."""
    if not isinstance(saved, dict) or not rec.get("machine") or saved.get("machine") != rec["machine"]:
        return
    present = {drive_id(d) for d in rec.get("drives", [])}
    old = {}
    for d in saved.get("drives", []) + saved.get("past_drives", []):
        key = drive_id(d)
        if key and key not in present and key not in old:
            old[key] = {k: d[k] for k in ("kind", "model", "serial", "size", "smart", "unused") if k in d}
            old[key]["last_seen"] = d.get("last_seen", saved.get("ts"))
    if old:
        rec["past_drives"] = list(old.values())[:16]
        while rec["past_drives"] and len(json.dumps(rec)) > MAX_RECORD_BYTES:
            rec["past_drives"].pop()
        if not rec["past_drives"]:
            del rec["past_drives"]


def drive_id(d):
    serial, model = d.get("serial"), d.get("model")
    if (isinstance(serial, str) and len(serial) >= 4 and len(set(serial)) > 1
            and isinstance(model, str) and model and type(d.get("size")) is int and 0 < d["size"] < 2**64):
        return model, serial, d["size"]


def drive_warning(d):
    h = d.get("smart") or {}
    if h.get("health") and h["health"] not in ("OK", "PASSED"):
        return "failed its health check"
    if any(_num(h.get(k)) > 0 for k in ("media_errors", "reallocated", "pending", "uncorrectable")):
        return "reported damaged sectors"
    if _num(h.get("wear")) >= 90:
        return f"{h['wear']}% worn"
    return ""


def drive_sightings(doc, now):
    """A tie or a conflicting serial is never a reason to suggest pulling a drive."""
    latest = {}
    for machine, m in sorted(doc["machines"].items()):
        rec = m.get("record") or {}
        for d in rec.get("drives", []) + rec.get("past_drives", []):
            key, ts = drive_id(d), d.get("last_seen", rec.get("ts"))
            if not key or type(ts) is not int or not 0 < ts <= now:
                continue
            prior = latest.get(key)
            if not prior or ts > prior[0]:
                latest[key] = ts, machine, d
            elif ts == prior[0] and prior[1] != machine:
                latest[key] = ts, prior[1] + ", " + machine, dict(d, unused=False)
    return sorted(latest.values(), key=lambda row: -row[0])


def drive_label(d):
    return f"{d.get('model') or d.get('dev')} ({size(d.get('size'))}, serial ending {str(d.get('serial') or '')[-6:]})"


def replacement(doc, name, now):
    """Only suggest checking an apparently unused, healthy drive of the right class and capacity."""
    if not isinstance(doc, dict) or doc.get("owner") is not True:
        return ""
    rec = ((doc.get("machines") or {}).get(name) or {}).get("record") or {}
    bad = [d for d in rec.get("drives", []) if drive_warning(d)]
    if len(bad) != 1 or not drive_id(bad[0]):
        return ""
    target = bad[0]
    for ts, where, d in drive_sightings(doc, now):
        if (d.get("unused") is True and d.get("kind") in ("SSD", "hard disk", "NVMe")
                and d.get("kind") == target.get("kind") and d["size"] >= target["size"]
                and drive_id(d) != drive_id(target) and not drive_warning(d)
                and (d.get("smart") or {}).get("health") in ("OK", "PASSED")):
            return (f"Before buying a replacement for {drive_label(target)}, check {drive_label(d)}, "
                    f"last seen on {where} at {when(ts)}. Verify fit, health and contents before use.")
    return ""


def usb_wifi_lines(doc, now, machine=None):
    """Newest recorded sighting across machines, retaining ties and never matching by model alone."""
    if doc.get("owner") is not True:
        return []
    sightings = {}
    for name, m in sorted((doc.get("machines") or {}).items()):
        if machine is not None and machine != name:
            continue
        for item in usb_wifi_history((m.get("record") or {}).get("usb_wifi"), now=now):
            model, mac, ts = item["usb"], item["mac"], item["last_seen"]
            key = (model, mac, "" if mac else name)
            latest, names = sightings.get(key, (0, []))
            if ts >= latest:
                sightings[key] = (ts, names + [name] if ts == latest else [name])
    lines = []
    for (model, mac, _), (ts, names) in sorted(sightings.items(), key=lambda x: -x[1][0]):
        card = f"card address {mac}" if mac else "individual adapter unknown"
        lines.append(f"- USB Wi-Fi {model} ({card}) last seen on {', '.join(names)} at {when(ts)}")
    return lines


def gateway(route_json):
    for r in _json(route_json, []) or []:
        if r.get("dst") == "default" and r.get("gateway"):
            return {"via": clean(r["gateway"], 40), "dev": clean(r.get("dev"), 20)}
    return {}


def resolvers(text):
    return [clean(x, 60) for x in re.findall(r"^nameserver\s+(\S+)", text or "", re.M)][:4]


def ssh_port(text):
    m = re.search(r"^\s*Port\s+(\d+)", text or "", re.M | re.I)
    return int(m.group(1)) if m else 22


def lan_ssh(ufw_text):
    """Whether the firewall lets SSH in from the local network, not only over Tailscale: the way in when Tailscale
    is down. "open" (no firewall), "allowed", "Tailscale only", or "" (unknown)."""
    t = ufw_text or ""
    if not t.strip():
        return ""
    if "Status: inactive" in t:
        return "open"
    for ln in t.splitlines():
        if re.match(r"\s*(22|22/tcp|OpenSSH|\d+/tcp)\b", ln) and "ALLOW" in ln and "tailscale" not in ln:
            return "allowed"
    return "Tailscale only"


def tailnet_devices(ts, box_ips):
    """Other devices on the tailnet (laptops, phones): what every machine can see of them without asking them."""
    out = []
    if not isinstance(ts, dict):
        return out
    users = {str(k): v for k, v in (ts.get("User") or {}).items()} if isinstance(ts.get("User"), dict) else {}
    for p in (ts.get("Peer") or {}).values():
        ips = [str(x) for x in p.get("TailscaleIPs") or []]
        if not ips or any(ip in box_ips for ip in ips):
            continue
        u = users.get(str(p.get("UserID"))) or {}
        out.append({"name": clean(p.get("HostName"), 63), "dns": clean(str(p.get("DNSName") or "").rstrip("."), 120),
                    "os": clean(p.get("OS"), 24), "ips": ips[:2], "online": bool(p.get("Online")),
                    "last_seen": clean(p.get("LastSeen"), 40), "user": clean(u.get("LoginName"), 80),
                    "key_expiry": clean(p.get("KeyExpiry"), 40), "shared": bool(p.get("ShareeNode"))})
    return sorted(out, key=lambda d: d["name"])[:40]


def ssh_fingerprints(paths):
    out = []
    for p in paths:
        t = _run(["ssh-keygen", "-lf", p], 5).strip()
        if t:
            out.append(clean(t, 160))
    return out


# ---------- laptops (`box laptop report`) ----------

LAPTOP_KEYS = {"name": 63, "os": 120, "model": 120, "serial": 80, "cpu": 120, "ram": 40, "disk": 200,
               "disk_health": 200, "battery": 120, "tailscale_ip": 40, "tailscale_name": 120, "user": 63,
               "agents": 300, "ssh": 300, "backup": 300, "notes": 600, "encryption": 120, "firmware": 120}


def clean_laptop(d, now=None):
    """A laptop report as the laptop's agent sent it, kept to known fields of bounded length, or None."""
    if not isinstance(d, dict):
        return None
    out = {k: clean(d.get(k), n) for k, n in LAPTOP_KEYS.items() if d.get(k) not in (None, "")}
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", out.get("name", "")):
        return None
    ts = d.get("ts")
    try:  # a laptop file is the account's own: Infinity or NaN must not break root's record
        out["ts"] = int(ts if isinstance(ts, (int, float)) and not isinstance(ts, bool) and 0 < ts < 1 << 40
                        else now or time.time())
    except (TypeError, ValueError, OverflowError):
        out["ts"] = int(time.time())
    return out


# ---------- the record ----------

def build(me, role, facts, now):
    """The record from collected facts (collect() as root, or a test's dict). Everything is cleaned here."""
    rec = {"v": V, "machine": me, "role": role, "ts": int(now)}
    if isinstance(facts.get("key"), str):
        rec["key"] = facts["key"][:2000]
    for k in ("about", "hardware", "boot", "network", "access", "treehouse"):
        if isinstance(facts.get(k), dict):
            rec[k] = facts[k]
    for k in ("drives", "mounts", "fstab", "devices"):
        if isinstance(facts.get(k), list):
            rec[k] = facts[k]
    accts = {}
    for name, a in sorted((facts.get("accounts") or {}).items()):
        if NAME_RE.fullmatch(name) and isinstance(a, dict):
            accts[name] = {"role": clean(a.get("role"), 16), "servers": [dict(s) for s in a.get("servers") or [] if isinstance(s, dict)][:60],
                           "containers": [clean(c, 80) for c in a.get("containers") or []][:40],
                           "t3_port": a.get("t3_port") if isinstance(a.get("t3_port"), int) else None,
                           "home_box": clean(a.get("home_box"), 63)}
            laps = [x for x in (clean_laptop(lp) for lp in a.get("laptops") or []) if x]
            if laps:
                accts[name]["laptops"] = laps[:MAX_LAPTOPS]
    rec["accounts"] = accts
    # keep it small (it travels between machines): drop the bulkiest optional parts first, then cut the accounts'
    # servers down step by step; what was left out is said in the record
    trimmed = []
    for k, what in (("devices", "the other devices on the tailnet"), ("fstab", "what is mounted at start"),
                    ("mounts", "free space")):
        if len(json.dumps(rec)) <= MAX_RECORD_BYTES:
            break
        if rec.pop(k, None) is not None:
            trimmed.append(what)
    for step, what in (("exec", "servers' commands and folders"), ("short", "servers past the first 10 per account"),
                       ("laptops", "laptop reports"), ("servers", "every account's servers and containers")):
        if len(json.dumps(rec)) <= MAX_RECORD_BYTES:
            break
        for a in accts.values():
            if step == "exec":
                for s in a["servers"]:
                    s.pop("exec", None)
                    s.pop("workdir", None)
            elif step == "short":
                a["servers"], a["containers"] = a["servers"][:10], a["containers"][:10]
            elif step == "laptops":
                a.pop("laptops", None)
            else:
                a["servers"], a["containers"] = [], []
        trimmed.append(what)
    if trimmed:
        rec["trimmed"] = trimmed
    return rec


def digest(rec):
    """A stable digest of a record (the roster says it, so the others fetch the full record only when it changed)."""
    return hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def public_copy(rec):
    """What goes into the roster, which every account on every machine can read: the friend-level view with no
    account in it."""
    return view(rec, "", False) if isinstance(rec, dict) else None


# The shape view() and render() rely on. dict: flat {str: scalar}; {k: spec}: an object whose k has that shape
# (other keys flat); [spec]: a list of that; str: one line of text. Anything else in a peer's record is dropped.
_FLAT = dict
_SHAPE = {
    "about": _FLAT, "hardware": _FLAT,
    "past_drives": [{"smart": _FLAT}],
    "drives": [{"smart": _FLAT, "mounts": [str], "parts": [{"mounts": [str]}]}],
    "mounts": [_FLAT], "fstab": [_FLAT],
    "boot": {"grub": _FLAT, "initrd": [{"waits": [str], "missing": [str]}], "efi": [str]},
    "network": {"interfaces": [{"ipv4": [str], "ipv6": [str]}], "gateway": _FLAT, "dns": [str]},
    "access": {"admins": [str], "host_keys": [str]},
    "treehouse": {"backup": _FLAT, "keeps_backups_for": [str], "failed_units": [str]},
    "devices": [{"ips": [str]}],
    "trimmed": [str],
}
_ACCOUNT = {"servers": [_FLAT], "containers": [str]}


_DROP = object()


def _scalar(v):
    if isinstance(v, str):
        return clean(v, 600)
    if v is None or isinstance(v, (bool, int, float)):
        return v
    return _DROP


def _shape(v, spec):
    """v made to fit spec (see _SHAPE), or _DROP."""
    if spec is str:
        return clean(v, 600) if isinstance(v, (str, int, float)) and not isinstance(v, bool) else _DROP
    if isinstance(spec, list):
        if not isinstance(v, list):
            return _DROP
        out = [_shape(x, spec[0]) for x in v[:64]]
        return [x for x in out if x is not _DROP]
    if not isinstance(v, dict):
        return _DROP
    sub = spec if isinstance(spec, dict) else {}
    out = {}
    for k, x in v.items():
        if not isinstance(k, str):
            continue
        y = _shape(x, sub[k]) if k in sub else _scalar(x)
        if y is not _DROP:
            out[clean(k, 64)] = y
    return out


def clean_record(r, peer):
    """A record another machine sent (its roster's copy, or the full one it gave root): signed for that machine,
    bounded size, every section the shape view() and render() expect (a wrong one is dropped), every string one
    clean line; else None. Never raises."""
    if not isinstance(r, dict) or r.get("v") != V or r.get("machine") != peer:
        return None
    try:
        if len(json.dumps(r)) > MAX_RECORD_BYTES * 2:
            return None
    except (TypeError, ValueError, RecursionError):
        return None
    out = {"v": V, "machine": peer}
    for k, x in r.items():
        if k in ("v", "machine", "accounts", "usb_wifi") or not isinstance(k, str):
            continue
        y = _shape(x, _SHAPE[k]) if k in _SHAPE else _scalar(x)
        if y is not _DROP:
            out[clean(k, 64)] = y
    accts = {}
    for name, raw in (r.get("accounts") if isinstance(r.get("accounts"), dict) else {}).items():
        a = _shape(raw, _ACCOUNT) if isinstance(name, str) and NAME_RE.fullmatch(name) else _DROP
        if a is _DROP:
            continue
        laps = [x for x in (clean_laptop(lp) for lp in (raw.get("laptops") if isinstance(raw.get("laptops"), list)
                                                         else [])[:MAX_LAPTOPS * 2]) if x]
        if laps:
            a["laptops"] = laps[:MAX_LAPTOPS]
        accts[name] = a
    out["accounts"] = accts
    wifi = usb_wifi_history(r.get("usb_wifi"))
    if wifi:
        out["usb_wifi"] = wifi
    return out


def view(rec, account, owner):
    """What `account` may read of one record. The owner accounts: everything. Friends: the machine, without
    serial numbers, network card addresses, the Wi-Fi name, fstab, other devices or other accounts."""
    if owner or not isinstance(rec, dict):
        return rec
    r = json.loads(json.dumps(rec))
    hw = r.get("hardware") or {}
    for k in PRIVATE_HW:
        hw.pop(k, None)
    for d in r.get("drives") or []:
        d.pop("serial", None)
    net = r.get("network") or {}
    for i in net.get("interfaces") or []:
        i.pop("mac", None)
    net.pop("wifi_ssid", None)
    net.pop("wake_mac", None)
    for k in ("fstab", "devices", "key", "usb_wifi", "past_drives"):
        r.pop(k, None)
    acc = r.get("access") or {}
    acc.pop("host_keys", None)
    acc.pop("admins", None)
    mine = (r.get("accounts") or {}).get(account)
    r["accounts"] = {account: mine} if mine else {}
    tr = r.get("treehouse") or {}
    bk = tr.get("backup")
    if isinstance(bk, dict) and bk:  # where: a folder or sftp:user@host:/path unless it's one of the machines
        where = str(bk.get("where") or "")
        if "backup_repo" in tr or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", where):
            bk.pop("where", None)
        bk.pop("error", None)
        bk["set"] = True
    for k in ("backup_repo", "keeps_backups_for", "public_tunnel"):
        tr.pop(k, None)
    return r


def views(here, records, accounts, owners, now):
    """{account: view document} for every account on this machine. records: {machine: (ts, record)}."""
    out = {}
    for acct in accounts:
        owner = acct in owners
        ms = {}
        for name, (ts, rec) in sorted(records.items()):
            ms[name] = {"ts": int(ts or 0), "here": name == here, "record": view(rec, acct, owner)}
        out[acct] = {"v": V, "here": here, "ts": int(now), "owner": owner, "machines": ms}
    return out


def laptops_of(doc, account=None):
    """Newest report per laptop across every machine's record: [{..., "account", "via"}]."""
    best = {}
    for mname, m in (doc.get("machines") or {}).items():
        for acct, a in ((m.get("record") or {}).get("accounts") or {}).items():
            if account and acct != account:
                continue
            for lp in a.get("laptops") or []:
                k = (acct, lp.get("name"))
                if k not in best or lp.get("ts", 0) > best[k].get("ts", 0):
                    best[k] = dict(lp, account=acct, via=mname)
    return sorted(best.values(), key=lambda x: (x["account"], x["name"]))


# ---------- text ----------

def _num(x):
    try:
        return float(x or 0)
    except (TypeError, ValueError):
        return 0.0


def size(n):
    n = _num(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB", "MB") or n >= 100 else f"{n:.1f} {unit}"
        n /= 1000
    return f"{n:.0f} TB"


def backup_often(bk):
    """From a record, which another machine may have written: anything unknown reads as hourly, as before this was kept."""
    import sbcommon as sb
    n = bk.get("every")
    return "once a day" if n == 24 else f"every {n} hours" if n in sb.BACKUP_EVERY[1:] else "hourly"


def when(ts):
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(_num(ts))) if _num(ts) > 0 else "never"
    except (OverflowError, OSError, ValueError):
        return "?"


def ago(ts, now):
    d = max(0, now - _num(ts))
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if d >= n:
            return f"{int(d // n)}{unit} ago"
    return "just now"


def missing_drives(rec):
    """Folders this machine's start waits for whose drive is no longer among its drives: [folder]. From its last record:
    mounted at start without `nofail`, by a UUID that no drive had."""
    have = {str(u).lower() for d in rec.get("drives") or [] for u in [d.get("uuid")] + [p.get("uuid") for p in d.get("parts") or []] if u}
    out = []
    for r in rec.get("fstab") or []:
        m = re.fullmatch(r"(?:UUID=|/dev/disk/by-uuid/)([0-9A-Fa-f-]+)", str(r.get("what") or ""))
        if have and m and m[1].lower() not in have and "nofail" not in str(r.get("options") or "").split(","):
            out.append(str(r.get("where")))
    return sorted(out)


def link_local(mac):
    """The IPv6 address a network card gives itself, the same in every stage of a start: fe80:: made from its MAC."""
    b = [int(x, 16) for x in mac.split(":")] if re.fullmatch(r"([0-9a-f]{2}:){5}[0-9a-f]{2}", mac or "") else []
    return str(ipaddress.IPv6Address(bytes([0xfe, 0x80, *[0] * 6, b[0] ^ 2, b[1], b[2], 0xff, 0xfe, *b[3:]]))) if b else ""


def start_steps(me, user, ts_ip, net, boot, missing):
    """A machine that stops while starting (nix/parts/recovery.nix, rescue.nix; docs/nixos.md section 3)."""
    steps = ["Give it 40 minutes first. A start that fails restarts by itself: three tries for a new version, then the last "
             "version that worked, then a small rescue system. Switching it off in between starts that over."]
    if ts_ip and boot.get("rescue") is not False and not boot.get("asks"):   # it takes the sign-in from the system drive
        steps.append(f"The rescue system answers at the same Tailscale address, as root with {user}'s SSH key: `ssh -o "
                     f"StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@{ts_ip}` (it has a host key of its own). There, "
                     "run `touch /run/treehouse-claimed` first, or it restarts after 30 minutes; the drives aren't mounted, `lsblk -f` "
                     "lists them.")
    cable = next((i for i in net.get("interfaces") or [] if i.get("kind") == "cable"), {})
    port = boot.get("early_ssh", 2222)
    if port and cable:
        at = [x for x in ((cable.get("ipv4") or [""])[0].split("/")[0], link_local(cable.get("mac"))) if x]
        steps.append(f"While it is still starting, with its cable in: from a machine on the same network, `ssh -p {port} root@ADDRESS` "
                     f"with {user}'s SSH key" + (". ADDRESS: " + ", or ".join(at) + (" (add % and your own network card's name)"
                                                 if at[-1].startswith("fe80") else "") if at else "")
                     + ". `journalctl -b` shows what it waits for, `systemctl reboot` tries again."
                     + (" It waits for a passphrase at every start: `systemd-tty-ask-password-agent --query` takes it."
                        if boot.get("asks") else ""))
    if missing:
        steps.append(f"Its configuration waits for a drive that isn't there any more (for {', '.join(missing)}), in every version, so "
                     "each start fails until it is back or taken out. Plug the drive in again. Or, from the rescue system: mount its "
                     "system drive on /mnt and its EFI partition on /mnt/boot, take that folder out of /mnt/etc/nixos (or give it "
                     "the option `nofail`), then `nixos-enter --root /mnt -c 'nixos-rebuild boot'`, and restart.")
    older = ("choose an older NixOS version, or \"treehouse rescue\"" if str(boot.get("firmware") or "UEFI").startswith("UEFI") else
             "choose \"treehouse rescue\", or an older version")
    steps.append(f"At the keyboard: press an arrow key as soon as the boot menu shows (it waits 3 seconds) and {older}. Nothing can "
                 "be typed into the menu's entries: that is switched off.")
    return steps


def recovery(rec, others, stale):
    """The steps to bring this machine back, worked out from its own facts: [str]."""
    me = rec.get("machine", "?")
    net, boot, acc, tr = rec.get("network") or {}, rec.get("boot") or {}, rec.get("access") or {}, \
        rec.get("treehouse") or {}
    steps = []
    wake = net.get("wake_mac")
    if wake:
        steps.append(f"Turn it on from another machine: `box wake {me}` (Wake-on-LAN to {wake}, needs its cable in "
                     "and the other machine on the same network).")
    else:
        steps.append("It can't be turned on over the network (no cable in its wired port): someone presses its power "
                     "button, or a smart plug turns it off and on if its BIOS powers on after a power cut.")
    ts_ip = (rec.get("about") or {}).get("tailscale_ip")
    lan = [i for i in net.get("interfaces") or [] if i.get("kind") in ("cable", "Wi-Fi") and i.get("ipv4")]
    user = acc.get("owner") or "the owner account"
    if ts_ip:
        steps.append(f"Over Tailscale: `ssh {me}` from another machine (or {user}@{ts_ip}).")
    if lan:
        addr = lan[0]["ipv4"][0].split("/")[0]
        if acc.get("lan_ssh") in ("allowed", "open"):
            steps.append(f"If Tailscale is down but the machine is up: from a computer on the same network, "
                         f"`ssh {user}@{addr}` (its last local address; the router may have given it another).")
        elif acc.get("lan_ssh"):
            steps.append(f"SSH from the local network is blocked by its firewall (Tailscale only), so when Tailscale "
                         f"is down only the keyboard gets in. Its last local address was {addr}.")
    steps += start_steps(me, user, ts_ip, net, boot, missing_drives(rec))
    bk = tr.get("backup") or {}
    if bk.get("where") or bk.get("set"):
        to = f" to {bk['where']}" if bk.get("where") else ""
        steps.append(f"Its files are backed up {backup_often(bk)}{to} (last good one {when(bk.get('last_ok'))}). "
                     "To rebuild it on new hardware: `box help backup`, \"Rebuilding a dead MACHINE\".")
    else:
        steps.append("It has no backup set up: whatever was only on its drives is lost with them.")
    if tr.get("main"):
        steps.append("It is the main machine (sign-ups, invites, the public site). If it's gone for good, make "
                     "another one the main machine: on it, `box machines main --help`; friends' accounts are "
                     "already copied to every machine.")
    if others:
        steps.append("Its friends' accounts also exist on " + ", ".join(sorted(others)) +
                     ", so people can keep working there (their files there are separate).")
    return steps


def render(doc, name, now=None, account=""):
    """One machine's record from a view document, as Markdown text for a person or an agent."""
    now = now or time.time()
    m = (doc.get("machines") or {}).get(name)
    if not m or not m.get("record"):
        return f"No record of {name} yet."
    rec, ts = m["record"], m.get("ts") or 0
    stale = not m.get("here") and now - ts > STALE_S
    ab, hw, bt, net, acc, tr = (rec.get(k) or {} for k in ("about", "hardware", "boot", "network", "access",
                                                            "treehouse"))
    L = [f"# {name}", ""]
    status = "this machine" if m.get("here") else (f"not heard from since {when(ts)} ({ago(ts, now)})" if stale
                                                    else f"answering (last record {ago(ts, now)})")
    L.append(f"- Status: {status}")
    role = "main machine" if tr.get("main") else ("secondary" if rec.get("role") == "secondary" else "only machine")
    L.append(f"- Role: {role}" + (", runs the public site" if tr.get("public_site") else ""))
    if ab:
        L.append(f"- System: {ab.get('os', '?')}, kernel {ab.get('kernel', '?')}, treehouse {ab.get('version', '?')}")
        if ab.get("tailscale_ip"):
            L.append(f"- Tailscale: {ab['tailscale_ip']}" + (f" ({ab['dns']})" if ab.get("dns") else ""))
        if ab.get("booted"):
            L.append(f"- Last started: {when(ab['booted'])}")
    if stale:
        L += ["", "## Bring it back", ""]
        others = [n for n in doc.get("machines") or {} if n != name]
        L += [f"{i}. {s}" for i, s in enumerate(recovery(rec, others, stale), 1)]
        cards = usb_wifi_lines(doc, now)
        if cards:
            L += ["", "If the connection failed, try a cable or check this adapter. Leave it in place if another machine needs it.",
                  cards[0]]
    hint = replacement(doc, name, now)
    if hint:
        L += ["", hint]
    L += ["", "## Hardware", ""]
    line = " ".join(x for x in (hw.get("vendor"), hw.get("model")) if x) or "unknown"
    L.append(f"- {line}" + (f" ({hw['chassis']})" if hw.get("chassis") else "")
             + (f", serial {hw['serial']}" if hw.get("serial") else ""))
    if hw.get("cpu"):
        L.append(f"- CPU: {hw['cpu']}, {hw.get('cores', '?')} cores / {hw.get('threads', '?')} threads")
    if hw.get("ram_bytes"):
        L.append(f"- Memory: {size(hw['ram_bytes'])}")
    if hw.get("bios_version"):
        L.append(f"- BIOS: {hw.get('bios_vendor', '')} {hw['bios_version']} ({hw.get('bios_date', '?')})".replace("  ", " "))
    if hw.get("board"):
        L.append(f"- Board: {hw.get('board_vendor', '')} {hw['board']}".replace("  ", " ")
                 + (f", serial {hw['board_serial']}" if hw.get("board_serial") else ""))
    if rec.get("drives"):
        L += ["", "## Drives", ""]
        for d in rec["drives"]:
            h = d.get("smart") or {}
            health = ", ".join(x for x in (h.get("health") and f"health {h['health']}",
                                           h.get("wear") is not None and f"{h['wear']}% worn",
                                           h.get("hours") and f"{h['hours']} hours on",
                                           h.get("media_errors") and f"{h['media_errors']} media errors",
                                           h.get("reallocated") and f"{h['reallocated']} reallocated sectors") if x)
            L.append(f"- {d.get('dev')}: {d.get('model') or 'unknown model'}, {d.get('kind')}, {size(d.get('size'))}"
                     + (f", serial {d['serial']}" if d.get("serial") else "") + (f" ({health})" if health else ""))
            for p in d.get("parts") or []:
                bits = [p.get("fstype") or p.get("type", ""), size(p.get("size"))]
                if p.get("uuid"):
                    bits.append(f"UUID {p['uuid']}")
                if p.get("label"):
                    bits.append(f"label {p['label']}")
                if p.get("mounts"):
                    bits.append("on " + ", ".join(p["mounts"]))
                L.append(f"  - {p.get('dev')}: " + ", ".join(b for b in bits if b))
    if rec.get("mounts"):
        L += ["", "## Space", ""]
        for mt in rec["mounts"]:
            L.append(f"- {mt.get('target')}: {size(mt.get('used'))} used of {size(mt.get('size'))} ({mt.get('source')})")
    if bt:
        L += ["", "## Startup", ""]
        L.append(f"- Firmware: {bt.get('firmware', '?')}; kernel line: `{bt.get('cmdline', '')}`")
        g = bt.get("grub") or {}
        if g:
            L.append("- Boot menu settings: " + "; ".join(f"{k} = {v!r}" for k, v in g.items()))
        for f in bt.get("initrd") or []:
            waits = ", ".join(f.get("waits") or []) or "nothing listed"
            miss = f.get("missing") or []
            L.append(f"- {f.get('file')}: waits for {waits}" + (f"; MISSING: {', '.join(miss)}" if miss else ""))
        for e in bt.get("efi") or []:
            L.append(f"- EFI entry: {e}")
    if rec.get("fstab"):
        L += ["", "## Mounted at start (fstab)", ""]
        L += [f"- {r.get('what')} on {r.get('where')} ({r.get('fstype')}, {r.get('options')})" for r in rec["fstab"]]
    if net:
        L += ["", "## Network", ""]
        for i in net.get("interfaces") or []:
            L.append(f"- {i.get('name')} ({i.get('kind')}, {i.get('state')})"
                     + (f", card address {i['mac']}" if i.get("mac") else "")
                     + (", " + ", ".join(i.get("ipv4") or []) if i.get("ipv4") else ""))
        if net.get("gateway"):
            L.append(f"- Router: {net['gateway'].get('via')} via {net['gateway'].get('dev')}")
        if net.get("dns"):
            L.append("- Name servers: " + ", ".join(net["dns"]))
        if net.get("wifi_ssid"):
            L.append(f"- Wi-Fi network: {net['wifi_ssid']}")
        if net.get("wake_mac"):
            L.append(f"- Wake-on-LAN: {net['wake_mac']}")
    L.extend(usb_wifi_lines(doc, now, name))
    if acc:
        L += ["", "## Getting in", ""]
        if acc.get("owner"):
            L.append(f"- Owner account: {acc['owner']}" + (f"; admins: {', '.join(acc['admins'])}"
                                                             if acc.get("admins") else ""))
        L.append(f"- SSH port {acc.get('ssh_port', 22)}; from the local network: {acc.get('lan_ssh') or 'unknown'}")
        for k in acc.get("host_keys") or []:
            L.append(f"- Host key: {k}")
        if acc.get("dashboard"):
            L.append(f"- Dashboard: {acc['dashboard']}")
    if tr:
        L += ["", "## treehouse", ""]
        bk = tr.get("backup") or {}
        if bk:
            L.append(f"- Backups: {backup_often(bk)}" + (f" to {bk['where']}" if bk.get("where") else "")
                     + (f" ({tr['backup_repo']})" if tr.get("backup_repo") and tr["backup_repo"] != bk.get("where") else "")
                     + f", last good {when(bk.get('last_ok'))}" + (f"; last error: {bk['error']}" if bk.get("error") else ""))
        if tr.get("keeps_backups_for"):
            L.append("- Keeps the backups of: " + ", ".join(tr["keeps_backups_for"]))
        if tr.get("failed_units"):
            L.append("- Failed services: " + ", ".join(tr["failed_units"]))
    accts = rec.get("accounts") or {}
    if accts:
        L += ["", "## Accounts and their servers", ""]
        for an, a in accts.items():
            L.append(f"- {an}" + (f" ({a['role']})" if a.get("role") else "")
                     + (f", T3 on port {a['t3_port']}" if a.get("t3_port") else ""))
            for s in a.get("servers") or []:
                bits = [("running" if s.get("running") else "stopped")]
                if s.get("importance"):
                    bits.append(s["importance"])
                if s.get("keep"):
                    bits.append("keep running")
                if s.get("port"):
                    bits.append(f"port {s['port']}")
                L.append(f"  - server {s.get('name')}: {s.get('about') or 'no description'} ({', '.join(bits)})"
                         + (f"; runs `{s['exec']}`" if s.get("exec") else "")
                         + (f" in {s['workdir']}" if s.get("workdir") else ""))
            if a.get("containers"):
                L.append("  - containers: " + ", ".join(a["containers"]))
            for lp in a.get("laptops") or []:
                L.append(f"  - laptop {lp.get('name')}: reported {when(lp.get('ts'))}")
    if rec.get("devices"):
        L += ["", "## Other devices on the tailnet (as this machine saw them)", ""]
        for d in rec["devices"]:
            L.append(f"- {d.get('name') if d.get('name') != 'device-of-shared-to-user' else 'a device shared in'} ({d.get('os') or '?'}, {', '.join(d.get('ips') or [])}): "
                     + ("online" if d.get("online") else f"last seen {d.get('last_seen') or '?'}")
                     + (f", {d['user']}" if d.get("user") else "")
                     + (f", key expires {d['key_expiry']}" if d.get("key_expiry") else ""))
    if rec.get("trimmed"):
        L += ["", "Left out to keep the record small: " + ", ".join(rec["trimmed"]) + "."]
    L += ["", f"Record taken {when(rec.get('ts'))} on {name}."]
    return "\n".join(L)


def render_laptop(lp, now=None):
    now = now or time.time()
    L = [f"# Laptop {lp.get('name')}", "",
         f"- Reported {when(lp.get('ts'))} ({ago(lp.get('ts'), now)}) by {lp.get('account')}, kept on {lp.get('via')}"]
    for k, label in (("model", "Model"), ("serial", "Serial"), ("os", "System"), ("firmware", "Firmware"),
                     ("cpu", "CPU"), ("ram", "Memory"), ("disk", "Disk"), ("disk_health", "Disk health"),
                     ("encryption", "Disk encryption"), ("battery", "Battery"), ("tailscale_ip", "Tailscale"),
                     ("tailscale_name", "Tailscale name"), ("user", "Account"), ("ssh", "SSH"),
                     ("agents", "Coding agents"), ("backup", "Backup"), ("notes", "Notes")):
        if lp.get(k):
            L.append(f"- {label}: {lp[k]}")
    return "\n".join(L)


def summary(doc, now=None):
    """One line per machine and laptop: the overview `box machines record` starts with."""
    now = now or time.time()
    L = []
    for name, m in sorted((doc.get("machines") or {}).items()):
        rec, ts = m.get("record") or {}, m.get("ts") or 0
        hw = rec.get("hardware") or {}
        state = "this machine" if m.get("here") else ("NOT HEARD FROM since " + when(ts) if now - ts > STALE_S
                                                      else "answering")
        L.append(f"- {name}: {state}; {hw.get('model') or 'unknown hardware'}"
                 + (f", {(rec.get('about') or {}).get('tailscale_ip')}" if (rec.get('about') or {}).get('tailscale_ip') else ""))
    for lp in laptops_of(doc):
        L.append(f"- laptop {lp['name']} ({lp['account']}): reported {ago(lp.get('ts'), now)}")
    L.extend(usb_wifi_lines(doc, now))
    if doc.get("owner") is True:
        for ts, where, d in drive_sightings(doc, now):
            note = drive_warning(d) or ("no partitions or filesystem detected" if d.get("unused") is True else "")
            if note or "last_seen" in d:
                L.append(f"- {drive_label(d)} last seen on {where} at {when(ts)}" + (f", {note}" if note else ""))
        for name in sorted(doc["machines"]):
            hint = replacement(doc, name, now)
            if hint:
                L.append(f"- {name}: {hint}")
    return "\n".join(L)


# ---------- collection (root, on the machine itself) ----------

def collect_slow(drive_list, boot_dir="/boot", run=_run, run_rc=_run_rc):
    """Drive health and what each startup file waits for: seconds of work, so cached (slow.json). A drive that is
    asleep is left asleep (`-n standby`) and left out here; collect() keeps its last health then."""
    out = {"smart": {}, "initrd": []}
    for d in drive_list:  # (run_rc says -1 without smartctl)
        dev = d.get("dev") or ""
        if re.fullmatch(r"/dev/[a-z0-9]+", dev):
            rc, text = run_rc(["smartctl", "-n", "standby", "-H", "-A", dev], 30)
            # exit status bits 0-1: bad command line, couldn't open it, or it's asleep: nothing to read. The other
            # bits (failing, old errors in its log) come with the full report, which is what's wanted then.
            s = smart(dev, text) if rc >= 0 and not rc & 3 else {}
            if s:
                out["smart"][dev] = s
    try:
        files = sorted(f for f in os.listdir(boot_dir) if re.fullmatch(r"(initrd\.img|initramfs)-[^/]+?(\.img)?", f))
    except OSError:
        files = []
    if shutil.which("lsinitrd"):
        for f in files[:6]:
            out["initrd"].append({"file": f, "waits": initrd_waits(run(["lsinitrd", os.path.join(boot_dir, f)], 60))})
    return out


def slow_key(boot_dir="/boot"):
    """Changes when a startup file or the drives change, so a kernel update or a new drive refreshes at once."""
    parts = []
    for d in (boot_dir, "/dev/disk/by-uuid", "/dev/disk/by-id"):
        try:
            for f in sorted(os.listdir(d)):
                parts.append(f"{f}:{int(os.lstat(os.path.join(d, f)).st_mtime)}")
        except OSError:
            pass
    # hashlib, never hash(): str hashes differ in every process, and this key is compared across runs
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def every_s(cfg):
    """How often a machine remakes its record: RECORD_EVERY_HOURS (default 24, at least 1)."""
    try:
        return max(1.0, float(cfg.get("RECORD_EVERY_HOURS") or 24)) * 3600
    except (TypeError, ValueError):
        return 24 * 3600.0


def change_key(cfg, me, role, public, boot_dir="/boot", laptops=()):
    """Changes when the machine itself changes (a restart, another treehouse version, a startup file or drive, its name, role, the machine
    list) or an account's laptop reports do (`laptops`: account_laptops of each): then the record is made again at
    once instead of waiting for the day. Cheap: a few directory listings and those small files. The same report sent
    again only has a new time, which doesn't count."""
    said = [[{k: v for k, v in lp.items() if k != "ts"} for lp in one] for one in laptops]
    boot = ""
    try:
        import sbpower
        boot = str(int(sbpower.boot_time() or 0))
    except Exception:  # noqa: BLE001
        pass
    return "|".join((boot, slow_key(boot_dir), me, role, str(bool(public)), str(sorted((cfg.get("BOXES") or "").split())),
                     str(cfg.get("BACKUP_DIR") or ""), sbdistro.nixos_commit(sbdistro.NIXOS_RUNNING),
                     hashlib.sha1(json.dumps(said, sort_keys=True).encode()).hexdigest()))


def efi_entries(text):
    return [clean(ln, 160) for ln in (text or "").splitlines() if re.match(r"Boot(Order|Current|\d{4})", ln)][:12]


def start_facts(d):
    """From the NixOS configuration (nix/parts/machine.nix): the early-boot SSH port (0: off), whether there is a rescue
    system, whether a start asks for a passphrase."""
    if not isinstance(d, dict):
        return {}
    import sbwarn
    return {"early_ssh": d["earlySsh"] if type(d.get("earlySsh")) is int else 2222, "rescue": d.get("rescue") is not False,
            "asks": any(not sbwarn.unlocks_itself(str(x.get("device") or "")) for x in d.get("asksAtStart") or [])}


def collect(sb, cfg, me, role, state_dir, extra=None, now=None):
    """This machine's facts, as root. extra: what fed-sync already knows (main role, public site, accounts' servers).
    Never raises for a missing tool: a fact it can't read is left out."""
    now = now or time.time()
    import platform
    import pwd
    ts = sb.tailscale_status() or {}
    self_ts = ts.get("Self") or {}
    about = {"hostname": clean(platform.node(), 63), "os": os_release(_read("/etc/os-release")),
             "kernel": clean(platform.release(), 60), "arch": clean(platform.machine(), 16),
             "tailscale_ip": clean(sb.boxes(cfg).get(me) or (self_ts.get("TailscaleIPs") or [""])[0], 40),
             "dns": clean(str(self_ts.get("DNSName") or "").rstrip("."), 120),
             "timezone": clean(_read("/etc/timezone") or os.path.basename(os.path.realpath("/etc/localtime")), 60)}
    try:
        import sbpower
        about["booted"] = int(sbpower.boot_time() or 0) or None
    except Exception:  # noqa: BLE001
        pass
    upd = sb.read_json(os.path.join(state_dir, "update.json"), {}) or {}
    runs = sbdistro.running_version(upd)     # a release by its name, as long as it is what runs
    about["version"] = clean(upd.get("version") if upd.get("version") and upd.get("commit_full") == runs else runs[:12], 40)
    hw = hardware(cpuinfo=_read("/proc/cpuinfo", 1 << 20), meminfo=_read("/proc/meminfo", 8192))
    dl = drives(_run(["lsblk", "-J", "-b", "-o", "NAME,PATH,TYPE,SIZE,MODEL,SERIAL,TRAN,ROTA,FSTYPE,UUID,PARTUUID,"
                                                 "LABEL,MOUNTPOINTS,PTTYPE"]))
    slow_path = os.path.join(state_dir, REL, "slow.json")
    slow = sb.read_json(slow_path, {}) or {}
    identities = {d["dev"]: drive_id(d) for d in dl if drive_id(d)}
    key = slow_key() + digest(identities)
    if not isinstance(slow, dict):
        slow = {}
    if slow.get("key") != key or now - _num(slow.get("ts")) > SLOW_EVERY:
        fresh = collect_slow(dl)
        old = slow.get("smart") if isinstance(slow.get("smart"), dict) else {}
        # /dev/sdb can be a different disk after a swap. Only retain a sleeping disk's own health.
        prior = slow.get("identities") or {}
        fresh["identities"] = {dev: list(k) for dev, k in identities.items()}
        fresh["smart"] = {**{dev: old[dev] for dev, k in fresh["identities"].items()
                             if dev in old and prior.get(dev) == k}, **fresh["smart"]}
        slow = {"key": key, "ts": int(now), **fresh}
        os.makedirs(os.path.dirname(slow_path), mode=0o755, exist_ok=True)
        sb.write_json(slow_path, slow, mode=0o600)
    for d in dl:
        if (slow.get("smart") or {}).get(d["dev"]):
            d["smart"] = slow["smart"][d["dev"]]
    have = set()
    try:
        have = set(os.listdir("/dev/disk/by-uuid"))
    except OSError:
        pass
    initrd = [dict(f, missing=[u for u in f.get("waits") or [] if u not in have]) for f in slow.get("initrd") or []]
    mounts = []
    seen = set()
    for ln in _read("/proc/mounts", 1 << 16).splitlines():
        p = ln.split()
        if len(p) < 3 or p[2] in SKIP_FS or p[2].startswith("fuse") or not p[0].startswith("/dev/") or p[0] in seen:
            continue
        seen.add(p[0])
        try:
            st = os.statvfs(p[1])
        except OSError:
            continue
        mounts.append({"source": clean(p[0], 80), "target": clean(p[1], 120), "fstype": clean(p[2], 24),
                       "size": st.f_blocks * st.f_frsize, "used": (st.f_blocks - st.f_bfree) * st.f_frsize})
    boot = {"firmware": "UEFI" if os.path.isdir("/sys/firmware/efi") else "BIOS (legacy)",
            "cmdline": clean(_read("/proc/cmdline"), 400), "grub": grub_cmdline(_read("/etc/default/grub", 16384)),
            "initrd": initrd, "efi": efi_entries(_run(["efibootmgr"], 10)), **start_facts(_json(_read("/etc/treehouse/machine.json", 1 << 16)))}
    ifs = interfaces(_run(["ip", "-j", "addr", "show"]))
    wifi = next((i["name"] for i in ifs if i["kind"] == "Wi-Fi" and i["state"] == "up"), "")
    ssid = ""
    if wifi:
        m = re.search(r"SSID:\s*(.+)", _run(["iw", "dev", wifi, "link"], 5))
        ssid = clean(m.group(1), 64) if m else ""
    try:
        import sbpower
        macs, why = sbpower.wake_target(sbpower.clean_report(sbpower.self_report()))
        wake = macs[0] if macs and not why else ""
    except Exception:  # noqa: BLE001
        wake = ""
    network = {"interfaces": ifs, "gateway": gateway(_run(["ip", "-j", "route", "show", "default"])),
               "dns": resolvers(_read("/run/systemd/resolve/resolv.conf") or _read("/etc/resolv.conf")),
               **({"wifi_ssid": ssid} if ssid else {}), **({"wake_mac": wake} if isinstance(wake, str) and wake else {})}
    owner = sb.owner_account(cfg)
    access = {"owner": owner.pw_name if owner else "", "admins": sorted(sb.admin_users(cfg)),
              "ssh_port": ssh_port(_read("/etc/ssh/sshd_config", 65536)),
              "lan_ssh": lan_ssh(_run(["ufw", "status"], 10)) if shutil.which("ufw") else "open",
              "host_keys": ssh_fingerprints(["/etc/ssh/ssh_host_ed25519_key.pub"]),
              "dashboard": f"http://{about['tailscale_ip']}:{cfg.get('WEB_PORT', '8090')}/me" if about["tailscale_ip"] else ""}
    bk = sb.read_json(os.path.join(state_dir, "backup.json"), {}) or {}
    repo = str(cfg.get("BACKUP_DIR") or "").strip()
    where = repo
    m = re.match(r"rest:https?://(?:[^@/]*@)?([0-9.]+):\d+", repo)
    if m:
        where = {ip: n for n, ip in sb.boxes(cfg).items()}.get(m.group(1), m.group(1))
    tr = dict(extra.get("treehouse") or {}) if extra else {}
    tr["backup"] = {"where": clean(where, 120), "last_ok": int(bk.get("last_ok") or 0) or None,
                    "every": sb.backup_every(cfg),
                    "error": clean(bk.get("error"), 200)} if repo else {}
    if repo and not m:
        tr["backup_repo"] = clean(repo, 200)
    try:
        tr["keeps_backups_for"] = sorted(f[:-5] for f in os.listdir("/etc/sharedbox/backup-serve")
                                         if f.endswith(".json"))[:16]
    except OSError:
        pass
    failed = _run(["systemctl", "list-units", "--state=failed", "--plain", "--no-legend", "--no-pager"], 10)
    tr["failed_units"] = [clean(ln.split()[0], 80) for ln in failed.splitlines() if ln.split()][:12]
    devices = tailnet_devices(ts, set(sb.boxes(cfg).values()))
    accounts = (extra or {}).get("accounts") or {}
    for name in list(accounts):
        try:
            pwd.getpwnam(name)
        except KeyError:
            accounts.pop(name)
    facts = {"about": about, "hardware": hw, "drives": dl, "mounts": mounts[:16], "boot": boot, "network": network,
             "access": access, "treehouse": tr, "devices": devices, "fstab": fstab(_read("/etc/fstab", 65536)),
             "accounts": accounts}
    return build(me, role, facts, now)


def plain_list(home, parts):
    """The names in home/parts..., opened one step at a time with O_NOFOLLOW (root lists a friend's folders: a
    symlink anywhere below home, even one swapped in while it looks, is never followed); [] when it can't."""
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(home or "/nonexistent", flags)
    except OSError:
        return []
    try:
        for part in parts:
            nfd = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nfd
        return os.listdir(fd)
    except OSError:
        return []
    finally:
        os.close(fd)


def account_laptops(uid, home, read_owned_fn):
    """The laptop reports one account saved (`box laptop report`)."""
    out = []
    names = sorted(plain_list(home, [".config", "treehouse", "laptops"]))
    for f in names[:MAX_LAPTOPS * 2]:
        if not f.endswith(".json"):
            continue
        text = read_owned_fn(home, [".config", "treehouse", "laptops", f], uid)
        lp = clean_laptop(_json(text[:MAX_LAPTOP_BYTES] if text else "", None))
        if lp:
            out.append(lp)
    return out[:MAX_LAPTOPS]


def account_facts(name, uid, home, rec, running_items, server_meta_fn, read_owned_fn, role=""):
    """One account's part of the record (root reads its files with read_owned_fn: every step owned by uid)."""
    servers = []
    names = sorted(f[3:-8] for f in plain_list(home, [".config", "systemd", "user"])
                   if f.startswith("sb-") and f.endswith(".service") and f not in ("sb-t3.service", "sb-t3-proxy.service"))
    live = {it.get("unit") for it in running_items or []}
    for n in names[:60]:
        m = server_meta_fn(home, n, uid) or {}
        servers.append({"name": clean(n, 80), "about": clean(m.get("about"), 200), "importance": m.get("importance") or "",
                        "keep": bool(m.get("keep")), "port": clean(m.get("port"), 8), "exec": clean(m.get("exec"), 300),
                        "workdir": clean(m.get("workdir"), 200), "running": f"sb-{n}.service" in live})
    containers = sorted({clean(x, 80) for it in running_items or [] if it.get("kind") in ("container", "database")
                         for x in (it.get("names") or [it.get("name")]) if x})
    port = (rec or {}).get("t3_port") or (rec or {}).get("port")
    return {"role": role, "servers": servers, "containers": containers[:40],
            "t3_port": port if isinstance(port, int) else None, "home_box": clean((rec or {}).get("home_box"), 63),
            "laptops": account_laptops(uid, home, read_owned_fn)}


def write_views(sb, state_dir, docs, owners, uid_gid):
    """docs: {account: view document}; uid_gid: {account: (uid, gid)}. Root writes each account's file 0640
    root:<their group>, so the account reads it with no root helper; files of accounts that are gone are removed."""
    d = os.path.join(state_dir, REL)
    os.makedirs(d, mode=0o755, exist_ok=True)
    os.chmod(d, 0o755)
    keep = set()
    heard = {}
    for acct, doc in docs.items():
        heard.update({n: m.get("ts") for n, m in (doc.get("machines") or {}).items()})
        if acct not in uid_gid or uid_gid[acct][1] is None:
            continue
        path = os.path.join(d, f"view-{acct}.json")
        keep.add(os.path.basename(path))
        old = sb.read_json(path, None)
        if isinstance(old, dict) and _no_ts(old) == _no_ts(json.loads(json.dumps(doc))):
            continue  # no record in it changed: no write every 5 minutes (the times go to heard.json)
        sb.write_json(path, doc, mode=0o640, owner=(0, uid_gid[acct][1]))
    if docs:  # machine names and times only: the same for every account
        sb.write_json(heard_path(state_dir), {"ts": max((x.get("ts") or 0 for x in docs.values()), default=0),
                                              "machines": heard}, mode=0o644)
    for f in os.listdir(d):
        if f.startswith("view-") and f.endswith(".json") and f not in keep:
            try:
                os.unlink(os.path.join(d, f))
            except OSError:
                pass


def _no_ts(doc):
    out = dict(doc, ts=0)
    out["machines"] = {n: dict(m, ts=0) if isinstance(m, dict) else m for n, m in (doc.get("machines") or {}).items()}
    return out


def with_heard(doc, heard):
    """A view document with the newer times from heard.json (a view is rewritten only when a record changes)."""
    hm = (heard or {}).get("machines") if isinstance(heard, dict) else None
    if not isinstance(hm, dict):
        return doc
    for n, m in (doc.get("machines") or {}).items():
        t = hm.get(n)
        if isinstance(m, dict) and isinstance(t, (int, float)) and t > _num(m.get("ts")):
            m["ts"] = int(t)
    if isinstance(heard.get("ts"), (int, float)) and heard["ts"] > _num(doc.get("ts")):
        doc["ts"] = int(heard["ts"])
    return doc


def view_path(state_dir, account):
    return os.path.join(state_dir, REL, f"view-{account}.json")


def heard_path(state_dir):
    return os.path.join(state_dir, REL, "heard.json")
