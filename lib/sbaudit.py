"""Security self-audit: look at the machine the way an attacker (or a compromised friend account) would.

Run as root by `sharedbox-health audit` and by the weekly report. Read-only: it never changes
the system. Each finding has a stable id so the report can say what is new since last time.

A finding is something to act on. What needs no action isn't one: files the machine's NixOS configuration writes,
another system's files kept on this disk (an old install, a backup copy) that no account can use, a friend's own key, an
owner-account key from a linked machine whose signed roster names it.

Areas: network exposure, sshd, privileged groups/sudo, home isolation, SSH key and persistence
changes, setuid inventory, world-writable system paths,
live compromise indicators (processes from /tmp or memfd, reverse shells, miners), kernel
hardening, pending (security) updates and reboot-required.
"""

import glob
import grp
import hashlib
import ipaddress
import json
import os
import pwd
import re
import stat
import subprocess
import sys
import time

import sbcommon as sb
import sbdistro as distro
import sbfed
import sbrecovery

AUDIT_DIR = os.path.join(sb.STATE_DIR, "audit")
LAST = os.path.join(AUDIT_DIR, "last.json")
BASELINE = os.path.join(AUDIT_DIR, "baseline.json")

RULES = 3   # raised when a check reports less than before: findings saved under older rules are not looked at again

SEV_ORDER = {"high": 0, "medium": 1, "low": 2, "info": 3}
TAILNET4 = ipaddress.ip_network("100.64.0.0/10")
TAILNET6 = ipaddress.ip_network("fd7a:115c:a1e0::/48")
PRIV_GROUPS = ("sudo", "admin", "wheel", "docker", "lxd", "incus-admin", "adm", "disk", "shadow",
               "libvirt", "systemd-journal", "log")   # log: Arch's adm
MINERS = re.compile(r"xmrig|kdevtmpfsi|kinsing|minerd|cpuminer|nbminer|t-rex|lolminer|phoenixminer"
                    r"|xmr-stak|ccminer|ethminer|\bsrbminer", re.I)
SUSPICIOUS_PORTS = {1080, 3333, 4444, 5555, 6666, 6667, 6697, 7777, 9050, 14444, 14433, 45700}
PRELOAD = "/etc/ld.so.preload"
WATCHED = ["/etc/sudoers", "/etc/sudoers.d/*", PRELOAD, "/etc/pam.d/*",
           "/etc/ssh/sshd_config", "/etc/ssh/sshd_config.d/*", "/etc/crontab", "/etc/cron.d/*",
           "/etc/cron.daily/*", "/etc/cron.hourly/*", "/etc/systemd/system/*.service",
           "/etc/systemd/system/*.timer", "/etc/profile.d/*", "/etc/environment",
           "/etc/security/*.conf", "/root/.bashrc", "/root/.profile", "/etc/rc.local",
           "/var/spool/cron/crontabs/*"]


def run(cmd, timeout=120):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def read(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def empty_preload(path):
    """An empty /etc/ld.so.preload loads nothing, and treehouse leaves one: systemd makes the file to have something to
    mount over when a request's sandbox hides it (sbreqagent.sandbox_argv). Only root may be able to write it."""
    if path != PRELOAD:
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == 0 and st.st_uid == 0 and not st.st_mode & 0o022


def in_store(path):
    """Whether a path leads into /nix/store: it comes from the machine's NixOS configuration, so it changes with
    every update and nobody edits it in place."""
    return os.path.realpath(path).startswith("/nix/store/")


def from_config(path):
    """The machine's NixOS configuration made this file: a link into the store, or (sudoers, files with a mode of their
    own) a copy of what /etc/static has for it. A switch rewrites those; who changes them changed the configuration."""
    if in_store(path):
        return True
    static = "/etc/static/" + path.removeprefix("/etc/")
    return path.startswith("/etc/") and sha(static) is not None and sha(static) == sha(path)


def out_of_reach(path, seen):
    """No ordinary account can get to this file: a folder above it is root's and closed to them. seen: a cache."""
    d = os.path.dirname(path)
    if d in seen:
        return seen[d]
    try:
        st = os.stat(d)
        shut = st.st_uid == 0 and not st.st_mode & 0o001 and (st.st_gid == 0 or not st.st_mode & 0o010)
    except OSError:
        shut = False
    seen[d] = shut or d != "/" and out_of_reach(d, seen)
    return seen[d]


def other_system(path, seen):
    """The top folder of another system's files that `path` belongs to (an old install, a backup copy, an unpacked
    image): it has its own usr and account list. "" when the file is this system's. seen: a cache."""
    d = os.path.dirname(path)
    if d == "/":
        return ""
    if d not in seen:
        seen[d] = other_system(d, seen) or (d if os.path.isdir(d + "/usr") and (
            os.path.isfile(d + "/etc/passwd") or os.path.lexists(d + "/etc/os-release")) else "")
    return seen[d]


def boxed_in(line):
    """An authorized_keys line that can't open a shell: only its own command, or nothing at all."""
    return bool(re.match(r'(\S*,)?(restrict|command=)', line.strip()))


def still_there(f):
    """A finding of the weekly full audit, looked at again: is the file still like that?"""
    kind, _, rest = f["id"].partition(":")
    path = rest.rsplit(":", 2)[0] if kind == "suidnew" else rest
    if kind not in ("suidnew", "suidhome", "suidcopy", "worldw"):
        return False   # the quick audit finds the others itself
    try:
        st = os.lstat(path)
    except OSError:
        return False
    if kind == "suidcopy":
        return not out_of_reach(path + "/x", {})
    return bool(st.st_mode & (0o002 if kind == "worldw" else 0o6000))


def nosuid_mounts():
    """Where filesystems are mounted without setuid: a setuid file there gives nobody anything."""
    out = []
    for line in (read("/proc/self/mounts") or "").splitlines():
        f = line.split()
        if len(f) > 3 and f[1] != "/" and "nosuid" in f[3].split(","):
            out.append(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), f[1]))
    return out


def sha(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:16]
    except OSError:
        return None


NIXOS_LOCK = "/etc/nixos/flake.lock"
PACKAGES_OLD_DAYS = 21      # a security release comes at least every week or so (.github/release.py)


class Audit:
    def __init__(self, cfg):
        self.cfg = cfg
        self.findings = []
        self.facts = {}           # non-finding info for the report (public services, logins...)
        self.baseline = sb.read_json(BASELINE, {}) or {}
        self.new_baseline = {}

    def add(self, fid, sev, title, detail="", fix=""):
        if any(f["id"] == fid for f in self.findings):   # v4 + v6 listeners etc.
            return
        self.findings.append({"id": fid, "sev": sev, "title": title, "detail": detail, "fix": fix})

    # ------------------------------------------------------------------ network
    def firewall_active(self):
        """Name of the active host firewall (NixOS: nftables, or iptables with networking.nftables off), or None."""
        rc, out = run(["nft", "list", "ruleset"])
        if rc == 0 and re.search(r"hook input .*policy drop", out):
            return "nftables"
        rc, out = run(["iptables", "-S", "INPUT"])   # iptables-nft without nft(8), or iptables-legacy
        if rc == 0 and re.search(r"^-P INPUT DROP", out, re.M):
            return "iptables"
        return None

    def check_exposure(self):
        fw = self.firewall_active()
        self.facts["firewall"] = fw or "off"
        rc, out = run(["ss", "-Htulnp"])
        exposed = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 5:
                continue
            proto, local = parts[0], parts[4]
            proc = re.search(r'\(\("([^"]+)"', line)
            proc = proc.group(1) if proc else "?"
            host, _, port = local.rpartition(":")
            host = host.strip("[]")
            iface = ""
            if "%" in host:
                host, iface = host.split("%", 1)
            if iface in ("lo", "tailscale0"):
                continue
            if host in ("*", "0.0.0.0", "::"):
                where = "all interfaces"
            else:
                try:
                    ip = ipaddress.ip_address(host)
                except ValueError:
                    continue
                if ip.is_loopback or ip in TAILNET4 or ip in TAILNET6 or ip.is_link_local:
                    continue
                where = host
            if proto == "udp" and port in ("68", "546", "41641", "5353"):   # dhcp, tailscale, mdns
                continue
            exposed.append((proto, port, proc, where))
        self.facts["exposed_ports"] = [f"{p}/{port} {proc} on {w}" for p, port, proc, w in exposed]
        groups = {}
        for proto, port, proc, where in exposed:
            if proc in ("sshd", "sshd-session") or (port == "22" and proc == "?"):
                continue
            if proc == "cloudflared" and proto == "udp":
                continue  # cloudflared's UDP sockets are its outbound tunnel
            groups.setdefault((proc, where), []).append(f"{proto}/{port}")
        for (proc, where), ports in groups.items():
            proto, port = ports[0].split("/")
            sev = "info" if fw else "medium"
            self.add(f"exposed:{proc}:{','.join(sorted(ports))}", sev,
                     f"{proc} listens on {', '.join(sorted(ports)[:6])}{' …' if len(ports) > 6 else ''} on {where} "
                     "(not just Tailscale)",
                     "Anyone on the LAN can reach it now; anyone on the internet could if a router port "
                     "is ever forwarded." + (f" Firewall ({fw}) is on, so check it blocks this port."
                                             if fw else " The firewall is OFF."),
                     "bind it to 127.0.0.1 or the Tailscale IP, or turn on the firewall "
                     "(see README: Firewall)")
        if not fw:
            self.add("firewall:off", "medium" if exposed else "low",
                     "No host firewall (nftables/iptables input policy is accept)",
                     "Nothing stops a new server from being reachable from the LAN/internet.",
                     "README: Firewall (allows Tailscale + LAN ssh, denies the rest)")

        # public internet via Tailscale Funnel
        rc, out = run(["tailscale", "funnel", "status", "--json"], timeout=10)
        public = []
        try:
            d = json.loads(out) if rc == 0 and out.strip() else {}
        except json.JSONDecodeError:
            d = {}
        for hostport, on in (d.get("AllowFunnel") or {}).items():
            if on:
                handlers = (d.get("Web") or {}).get(hostport, {}).get("Handlers", {})
                tgt = ", ".join(f"{p} -> {h.get('Proxy') or h.get('Path') or h.get('Text', '')}"
                                for p, h in handlers.items())
                public.append(f"https://{hostport} {tgt}".strip())
        self.facts["public"] = public
        prev = set(self.baseline.get("public", []))
        for p in public:
            if p not in prev and "public" in self.baseline:
                self.add(f"public-new:{p}", "medium", f"Newly public on the internet: {p}",
                         "Tailscale Funnel started exposing this since the last audit.",
                         "if unexpected: tailscale funnel reset")
        self.new_baseline["public"] = public

    # ------------------------------------------------------------------ ssh
    def check_sshd(self):
        rc, out = run(["sshd", "-T"])
        if rc != 0:
            return
        conf = {}
        for line in out.splitlines():
            k, _, v = line.partition(" ")
            conf.setdefault(k.lower(), v)  # newer OpenSSH prints keys as written (PermitRootLogin), older lowercase
        if conf.get("passwordauthentication") == "yes":
            self.add("sshd:password", "high", "sshd accepts passwords", "Password guessing is possible.",
                     "PasswordAuthentication no")
        if conf.get("kbdinteractiveauthentication") == "yes":
            self.add("sshd:kbd", "medium", "sshd allows keyboard-interactive auth", "",
                     "KbdInteractiveAuthentication no")
        if conf.get("permitrootlogin") not in ("no", "prohibit-password", "without-password"):
            self.add("sshd:root", "high", f"sshd PermitRootLogin={conf.get('permitrootlogin')}", "",
                     "PermitRootLogin no")
        if not conf.get("allowgroups") and not conf.get("allowusers"):
            for pw in pwd.getpwall():   # without a list every account with a key gets in: only the wrong ones matter
                if 0 < pw.pw_uid < 1000 and not pw.pw_shell.endswith(("nologin", "false")) and any(
                        not boxed_in(ln) for p in key_files(pw) for ln in key_lines(read(p))):
                    self.add(f"sshd:service:{pw.pw_name}", "medium", f"the service account {pw.pw_name} can log in over "
                             "ssh", "It has a key and a shell, and sshd has no AllowGroups.",
                             "take its key or its shell away, or set AllowGroups")
        if conf.get("x11forwarding") == "yes":
            self.add("sshd:x11", "low", "sshd X11Forwarding yes", "", "X11Forwarding no")
        if conf.get("permittunnel", "no") != "no":
            self.add("sshd:tun", "low", "sshd PermitTunnel enabled", "", "PermitTunnel no")
        if conf.get("passwordauthentication") == "yes" and int(conf.get("maxauthtries", "6")) > 4:
            self.add("sshd:tries", "low", f"sshd MaxAuthTries {conf.get('maxauthtries')}", "",
                     "MaxAuthTries 3")

    # ------------------------------------------------------------------ accounts
    def check_accounts(self):
        admins = set(sb.admin_users(self.cfg)) | {"root"}
        friends = set()
        try:
            friends = set(grp.getgrnam(self.cfg["FRIENDS_GROUP"]).gr_mem)
        except KeyError:
            pass
        for pw in pwd.getpwall():
            if pw.pw_gid == _gid(self.cfg["FRIENDS_GROUP"]):
                friends.add(pw.pw_name)
            if pw.pw_uid == 0 and pw.pw_name != "root":
                self.add(f"uid0:{pw.pw_name}", "high", f"account {pw.pw_name} has uid 0 (a second root)", "",
                         f"userdel {pw.pw_name} after investigating")
        for g in PRIV_GROUPS:
            try:
                members = set(grp.getgrnam(g).gr_mem)
            except KeyError:
                continue
            for m in members:
                if m in friends:
                    self.add(f"privgroup:{g}:{m}", "high", f"friend {m} is in privileged group {g}",
                             f"Membership in {g} is root-equivalent or exposes logs/secrets.",
                             f"gpasswd -d {m} {g}")
                elif g in ("sudo", "admin", "wheel", "docker", "lxd", "incus-admin", "disk") and m not in admins:
                    self.add(f"privgroup:{g}:{m}", "medium",
                             f"{m} is in {g} (root-equivalent) but not in ADMIN_USERS", "",
                             "add to ADMIN_USERS if intended, else remove from the group")
        shadow = read("/etc/shadow")
        for line in (shadow or "").splitlines():
            f = line.split(":")
            if len(f) > 1 and f[1] == "":
                self.add(f"emptypw:{f[0]}", "high", f"account {f[0]} has an EMPTY password", "",
                         f"passwd -l {f[0]}")
        for path in ["/etc/sudoers"] + glob.glob("/etc/sudoers.d/*"):
            if from_config(path):   # the machine's configuration says so (ownerPasswordlessSudo): decided, not found
                continue
            for line in (read(path) or "").splitlines():
                s = line.strip()
                if s and not s.startswith("#") and "NOPASSWD" in s:
                    self.add(f"nopasswd:{path}:{sha_str(s)}", "medium",
                             f"passwordless sudo rule in {path}", s,
                             "anyone who gets that account gets root without a password")
        self.facts["friends"] = sorted(friends)

    def check_homes(self):
        for pw in pwd.getpwall():
            h = pw.pw_dir
            if not h.startswith("/home/") or not os.path.isdir(h):
                continue
            try:
                st = os.stat(h)
            except OSError:
                continue
            if st.st_mode & 0o007:
                self.add(f"home:{pw.pw_name}", "medium",
                         f"/home/{pw.pw_name} is accessible to other users (mode {oct(st.st_mode & 0o777)})",
                         "Other friends (or an attacker in any account) can read files there.",
                         f"chmod 750 {h}")
            ssh = os.path.join(h, ".ssh")
            for p in (ssh, os.path.join(ssh, "authorized_keys")):
                try:
                    st = os.lstat(p)
                except OSError:
                    continue
                if st.st_mode & 0o022 or st.st_uid not in (0, pw.pw_uid):
                    self.add(f"sshperm:{p}", "high", f"{p} is writable by someone other than its owner",
                             "Another user could add their key and log in as this account.",
                             f"chown {pw.pw_name} {p}; chmod go-w {p}")

    def check_keys(self):
        keys, lines_of = {}, {}
        for pw in pwd.getpwall():
            for p in key_files(pw):
                txt = None if from_config(p) else read(p)
                if txt is None:
                    continue
                lines = key_lines(txt)
                lines_of[p] = {hashlib.sha256(l.encode()).hexdigest(): l for l in lines}
                keys[p] = sorted(lines_of[p])
                for l in lines:
                    if re.match(r"\S+=", l) and pw.pw_uid == 0:
                        self.add(f"rootkeyopt:{sha_str(l)}", "low", "root authorized_keys has key options", l[:120])
        # The whole line counts: part of it (the comment, before) can be copied onto another key, and dropping a
        # restriction like command= matters too. A baseline from before that is compared its own way until the next save.
        prev, name = self.baseline.get("key_lines"), lambda h, l: h
        if prev is None:
            prev, name = self.baseline.get("keys"), lambda h, l: old_key_name(l)
        own = sb.owner_account(self.cfg) if prev is not None else None
        linked = linked_owner_keys(self.cfg, time.time()) if own else set()
        friends = {os.path.join(pw.pw_dir, "") for pw in pwd.getpwall()
                   if sb.cfg_int(self.cfg, "FRIEND_UID_MIN") <= pw.pw_uid <= sb.cfg_int(self.cfg, "FRIEND_UID_MAX")} \
            if prev is not None else set()
        if prev is not None:
            for p, ks in keys.items():
                if p.startswith(tuple(friends)):   # a friend's own laptop on their own account: theirs to add
                    continue
                before = set(prev.get(p, []))
                added = {h[:12] for h in ks if name(h, lines_of[p][h]) not in before
                         and not (own and p in key_files(own) and sbfed.key_print(lines_of[p][h]) in linked)}
                if added:
                    self.add(f"newkey:{p}:{','.join(sorted(added))}", "medium",
                             f"new SSH key(s) in {p} since last audit",
                             "Expected if a laptop or another linked machine was just added. Otherwise this is "
                             "how attackers keep access.", f"review {p}")
        self.new_baseline["key_lines"] = keys

    # ------------------------------------------------------------------ persistence / tampering
    def check_watched(self):
        def ours(p):
            n = os.path.basename(p)
            return (re.match(r"(\d+-)?(sharedbox|treehouse)[-.]", n) is not None or n in (
                "cloudflared.list", "google-chrome.list", "google-chrome.sources", "google-chrome", "docker.sources"))
        hashes = {}
        for pat in WATCHED:
            for p in glob.glob(pat):
                if os.path.isfile(p) and not from_config(p) and not empty_preload(p):
                    hashes[p] = sha(p)
        prev = self.baseline.get("watched")
        if prev is not None:
            changed = sorted(p for p in hashes if prev.get(p) != hashes[p])
            for p in changed:
                if ours(p):  # treehouse's own services, or a vendor source its installs add (shows in the update log)
                    continue
                kind = "new" if p not in prev else "changed"
                self.add(f"watched:{p}:{hashes[p]}", "medium", f"{kind} since last audit: {p}",
                         "Sensitive file (login, sudo, cron, boot-time services). Fine if you or an "
                         "update did it; otherwise investigate.", "")
        if os.path.exists("/etc/ld.so.preload") and (read("/etc/ld.so.preload") or "").strip():
            self.add("ldpreload", "high", "/etc/ld.so.preload is set (classic rootkit hook)",
                     read("/etc/ld.so.preload")[:200])
        self.new_baseline["watched"] = hashes

    def check_setuid(self):
        # Nix never keeps a setuid file in its store, and the store is most of the files on a NixOS disk
        skip = ["/proc", "/sys", "/home/*/.local/share/docker", "/var/lib/docker", "/snap", "/nix/store",
                *(re.sub(r"([\\*?\[])", r"\\\1", m) for m in nosuid_mounts())]
        paths = [a for p in skip for a in ("-o", "-path", p)][1:]
        rc, out = run(["find", "/", "-xdev", "(", *paths, ")", "-prune", "-o", "-type", "f", "(", "-perm", "-4000", "-o",
                       "-perm", "-2000", ")", "-printf", "%U %G %m %p\\n"], timeout=600)
        if rc == -1:  # timed out: keep the old baseline rather than flag every setuid file as new next time
            self.new_baseline["setuid"] = self.baseline.get("setuid") or {}
            return
        found, shut, systems = {}, {}, {}
        for line in out.splitlines():
            uid, gid, mode, path = line.split(" ", 3)
            # what running it would give: root or a system account. An account's own setuid files give nobody more
            if not (int(mode[-4]) & 4 and int(uid) < 1000 or int(mode[-4]) & 2 and int(gid) < 1000 and gid != "100") \
                    or out_of_reach(path, shut):
                continue
            top = other_system(path, systems)
            if top:   # its setuid programs miss every fix since it was copied; one folder's mode closes them all
                self.add(f"suidcopy:{top}", "medium", f"every account can run the setuid programs of the old system copy "
                         f"in {top}", "They are as old as the copy, so known holes in them stay open.", f"chmod 700 {top}")
                continue
            found[path] = f"{uid}:{mode}"
            if uid == "0" and re.match(r"/(home|tmp|var/tmp|dev/shm|srv)/", path):
                self.add(f"suidhome:{path}", "high", f"root-owned setuid/setgid file in a user-writable area: {path}",
                         "This is a planted privilege escalation backdoor unless you made it.", f"rm {path}")
        prev = self.baseline.get("setuid")
        if prev is not None:
            for p in sorted(set(found) - set(prev)):
                if any(f["id"] == f"suidhome:{p}" for f in self.findings):
                    continue
                self.add(f"suidnew:{p}:{found[p]}", "medium", f"new setuid/setgid binary: {p}",
                         "Fine after installing a package that ships one; otherwise suspicious.", "")
        self.new_baseline["setuid"] = found

    def check_writable(self):
        hits, shut, systems = [], {}, {}
        for top in ("/etc", "/usr", "/opt", "/boot", sb.LIB_DIR, "/var/lib/sharedbox", "/srv"):
            for root, dirs, files in os.walk(top):
                if root.startswith(("/usr/src", "/var/lib/sharedbox/requests")):
                    dirs[:] = []
                    continue
                for n in dirs + files:
                    p = os.path.join(root, n)
                    try:
                        st = os.lstat(p)
                    except OSError:
                        continue
                    if stat.S_ISLNK(st.st_mode):
                        continue
                    if not st.st_mode & 0o002 or stat.S_ISDIR(st.st_mode) and st.st_mode & 0o1000 \
                            or stat.S_ISREG(st.st_mode) and not st.st_size and n.endswith(".lock"):   # uv's, made so
                        continue
                    # /srv: servers' own data, not the system's, unless it's root's
                    if top != "/srv" and st.st_uid < 1000 or st.st_uid == 0:
                        if not out_of_reach(p, shut) and not other_system(p, systems):
                            hits.append(p)
                if len(hits) > 50:
                    break
        for p in hits[:20]:
            self.add(f"worldw:{p}", "high", f"world-writable system path: {p}",
                     "Any user can modify it; if root ever runs or reads it, that is root for everyone.",
                     f"chmod o-w {p}")

    # ------------------------------------------------------------------ live compromise indicators
    def check_processes(self):
        tcp_inodes = _tcp_socket_inodes()
        for pid in filter(str.isdigit, os.listdir("/proc")):
            try:
                exe = os.readlink(f"/proc/{pid}/exe")
                uid = int(re.search(r"^Uid:\s+(\d+)", read(f"/proc/{pid}/status"), re.M).group(1))
                cmd = (read(f"/proc/{pid}/cmdline") or "").replace("\0", " ").strip()
            except (OSError, AttributeError, TypeError):
                continue
            user = _uname(uid)
            label = f"pid {pid} ({user}): {cmd[:100] or exe}"
            base = os.path.basename(exe.replace(" (deleted)", ""))
            if exe.startswith("/memfd:") and not re.match(r"/memfd:(runc_cloned|crun_cloned)", exe):   # containers' own
                self.add(f"memfd:{user}:{base}", "high", "process running from memory only (fileless)", label,
                         "investigate, then sharedbox-admin kill USER")
            elif re.match(r"/(tmp|var/tmp|dev/shm|run/user/\d+)/", exe) and running_hours(pid) > TMP_HOURS:
                # agents' builds and tests do this all day; what stays is worth a look
                self.add(f"tmpexe:{user}:{base}", "medium", f"program running from a temp folder for hours: {base}",
                         f"{label} ({exe})", "find out what started it")
            if MINERS.search(base) or MINERS.search(os.path.basename(cmd.split(" ")[0])):   # not the arguments: a prompt or
                # a search can name one
                self.add(f"miner:{user}:{base}", "high", "crypto-miner process", label,
                         f"sharedbox-admin suspend {user}")
            if base in ("sh", "bash", "dash", "zsh", "python3", "perl", "nc", "ncat", "socat", "php"):
                try:
                    fd0 = os.readlink(f"/proc/{pid}/fd/0")
                except OSError:
                    continue
                m = re.match(r"socket:\[(\d+)\]", fd0)
                if m and m.group(1) in tcp_inodes:
                    self.add(f"revshell:{user}:{base}", "high",
                             "shell with its input wired to a TCP connection (reverse shell)",
                             f"{label} <-> {tcp_inodes[m.group(1)]}", f"sharedbox-admin kill {user}")
        rc, out = run(["ss", "-Htnp", "state", "established"])
        for line in out.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            peer = parts[3]
            port = int(peer.rpartition(":")[2] or 0)
            if port in SUSPICIOUS_PORTS and outside(peer.rpartition(":")[0]):
                proc = re.search(r'\(\("([^"]+)"', line)
                self.add(f"outport:{port}:{proc.group(1) if proc else '?'}", "medium",
                         f"outbound connection to port {port} (mining pool / IRC / proxy port)",
                         line.strip()[:200])

    # ------------------------------------------------------------------ hardening + updates
    def check_kernel(self):
        want = {"kernel/kptr_restrict": 1, "kernel/dmesg_restrict": 1, "kernel/yama/ptrace_scope": 1,
                "fs/protected_symlinks": 1, "fs/protected_hardlinks": 1, "fs/protected_regular": 1,
                "fs/protected_fifos": 1, "kernel/unprivileged_bpf_disabled": 1,
                "net/ipv4/tcp_syncookies": 1}
        if (read("/proc/sys/fs/suid_dumpable") or "").strip() == "1":   # 2, only root reads them, is systemd's own
            self.add("sysctl:fs/suid_dumpable", "low", "every account can read crash dumps of setuid programs", "",
                     'boot.kernel.sysctl."fs.suid_dumpable" = 0; in /etc/nixos')
        for k, v in want.items():
            cur = read(f"/proc/sys/{k}")
            if cur is None:
                continue
            cur = int(cur.split()[0])
            if cur < v:
                self.add(f"sysctl:{k}", "low", f"sysctl {k.replace('/', '.')} = {cur} (want {v})", "",
                         f"boot.kernel.sysctl.\"{k.replace('/', '.')}\" = {v}; in /etc/nixos")

    def check_updates(self):
        """The system's packages, treehouse and the kernel all arrive with treehouse's own nightly update."""
        on = (self.cfg.get("AUTO_UPDATE") or "1").strip().lower() not in ("0", "no", "off", "false")
        self.facts["auto_updates"] = "every night, with treehouse's update" if on else "off"
        age = system_days()
        if not on and age > UPDATED_BY_HAND_DAYS:   # off is a choice; that nobody updated since is the finding
            self.add("unattended", "medium", f"automatic updates are off and nobody updated for {age:.0f} days", "",
                     "turn automatic updates on, or update now")
        for what, w in sorted(sbrecovery.read_waits(sb.STATE_DIR).items()):
            if w["nights"] >= sbrecovery.WAIT_NIGHTS:
                self.add(f"waiting:{what}", "medium", f"{what} waiting for {w['nights']} nights: {w['why']}", "", w["fix"])
        # what the running configuration was built from: nixpkgs carries every package's security fixes
        nodes = (sb.read_json(NIXOS_LOCK, {}) or {}).get("nodes") or {}
        made = [int(lk.get("lastModified") or 0) for lk in ((n.get("locked") or {}) for n in nodes.values())
                if lk.get("repo") == "nixpkgs"]
        if made and max(made):
            old = (time.time() - max(made)) / 86400
            self.facts["packages_from_days"] = round(old, 1)
            if old > PACKAGES_OLD_DAYS:
                self.add("packages-old", "medium", f"the system's packages are {old:.0f} days old: newer security fixes "
                         "aren't here", "", "install the newest treehouse release")
        age = distro.nixos_reboot_required()
        if age is not None:
            self.facts["reboot_required_days"] = round(age, 1)
            if age > 3:
                self.add("reboot", "medium", f"reboot pending for {age:.0f} days (kernel fixes not active)")

    # ------------------------------------------------------------------ driver
    def run_all(self, deep=True):
        checks = [self.check_exposure, self.check_sshd, self.check_accounts, self.check_homes,
                  self.check_keys, self.check_watched, self.check_processes, self.check_kernel,
                  self.check_updates]
        if deep:
            checks += [self.check_setuid, self.check_writable]
        tty = sys.stderr.isatty()
        for c in checks:
            name = getattr(c, "__name__", "check").replace("check_", "")
            t0 = time.time()
            if tty:
                print(f"  checking {name}...", end="", file=sys.stderr, flush=True)
            try:
                c()
            except Exception as e:  # one broken check must not kill the report
                self.add(f"auditerr:{getattr(c, '__name__', 'check')}", "low",
                         f"audit check {getattr(c, '__name__', '?')} failed: {e}")
            if tty:
                print(f" {time.time() - t0:.1f}s", file=sys.stderr, flush=True)
        self.findings.sort(key=lambda f: (SEV_ORDER[f["sev"]], f["id"]))
        return self.findings

    def save(self, deep=True):
        """Persist results; returns (new, resolved) relative to the previous saved run."""
        os.makedirs(AUDIT_DIR, mode=0o700, exist_ok=True)
        prev = sb.read_json(LAST, {}) or {}
        prev_ids = {f["id"] for f in prev.get("findings", [])}
        cur_ids = {f["id"] for f in self.findings}
        new = [f for f in self.findings if f["id"] not in prev_ids] if prev else []
        resolved = [f for f in prev.get("findings", []) if f["id"] not in cur_ids]
        base = dict(self.baseline)
        base.update(self.new_baseline)
        if not deep:   # quick runs don't refresh the deep baselines
            for k in ("setuid",):
                base[k] = self.baseline.get(k, base.get(k))
        sb.write_json(BASELINE, base, mode=0o600)
        sb.write_json(LAST, {"ts": int(time.time()), "rules": RULES, "findings": self.findings, "facts": self.facts},
                      mode=0o600)
        return new, resolved


TMP_HOURS = 12
UPDATED_BY_HAND_DAYS = 14


def key_files(pw):
    return [os.path.join(pw.pw_dir, ".ssh", n) for n in ("authorized_keys", "authorized_keys2")] \
        + [f"/etc/ssh/authorized_keys.d/{pw.pw_name}"]   # NixOS: users.users.NAME.openssh.authorizedKeys


def key_lines(txt):
    return sorted(ln.strip() for ln in (txt or "").splitlines() if ln.strip() and not ln.startswith("#"))


def old_key_name(line):
    """How baselines without "key_lines" remember a key."""
    w = line.split()
    return w[-2][-12:] if len(w) >= 2 else line[:12]


def linked_owner_keys(cfg, now):
    """Fingerprints of the owner account's keys on the linked machines, from their rosters: fed-sync checked each one's
    signature before it kept it. Only machines in BOXES that still publish."""
    docs = (sb.read_json(os.path.join(sb.STATE_DIR, sbfed.STATE_REL), {}) or {}).get("docs") or {}
    out = set()
    for name in sb.boxes(cfg):
        d = docs.get(name)
        if sbfed.fresh(d, now) and isinstance(d.get("owner_keys"), list):
            out |= {k for k in d["owner_keys"][:sbfed.MAX_KEYS] if isinstance(k, str) and sbfed.PRINT_RE.fullmatch(k)}
    return out


def running_hours(pid):
    try:
        start = int(read(f"/proc/{pid}/stat").rpartition(")")[2].split()[19]) / os.sysconf("SC_CLK_TCK")
        return (float(read("/proc/uptime").split()[0]) - start) / 3600
    except (AttributeError, IndexError, ValueError):
        return 0


def outside(host):
    """An address on the internet: not this machine, the local network or Tailscale."""
    try:
        ip = ipaddress.ip_address(host.strip("[]").partition("%")[0])
    except ValueError:
        return True
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip in TAILNET4 or ip in TAILNET6)


def system_days():
    """Days since this machine's system was last switched to another version."""
    try:
        return (time.time() - os.lstat("/nix/var/nix/profiles/system").st_mtime) / 86400
    except OSError:
        return 0


def _gid(name):
    try:
        return grp.getgrnam(name).gr_gid
    except KeyError:
        return -1


def _uname(uid):
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def sha_str(s):
    return hashlib.sha256(s.encode()).hexdigest()[:10]


def _tcp_socket_inodes():
    """inode -> 'remote ip:port' for TCP sockets connected to a non-loopback peer."""
    out = {}
    for path, v6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
        for line in (read(path) or "").splitlines()[1:]:
            f = line.split()
            if len(f) < 10 or f[3] != "01":   # ESTABLISHED
                continue
            rip, rport = f[2].split(":")
            try:
                if v6:
                    b = bytes.fromhex(rip)
                    ip = ipaddress.IPv6Address(b"".join(b[i:i + 4][::-1] for i in range(0, 16, 4)))
                    if ip.ipv4_mapped:
                        ip = ip.ipv4_mapped
                else:
                    ip = ipaddress.IPv4Address(bytes.fromhex(rip)[::-1])
            except ValueError:
                continue
            if ip.is_loopback:
                continue
            out[f[9]] = f"{ip}:{int(rport, 16)}"
    return out
