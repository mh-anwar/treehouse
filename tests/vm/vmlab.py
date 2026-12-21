#!/usr/bin/env python3
"""vmlab: QEMU/KVM lab for treehouse boot-safety and remote-recovery tests.

Python 3 stdlib only. Everything big (images, VM overlays, logs, results) lives
under $VMLAB_HOME (default ~/vmlab-recovery), never in the repo.

    vmlab.py build [--variants uefi,bios]     download + verify the Ubuntu cloud image, build base images
                                              (refuses while VMs built on the old ones exist; --force destroys them)
    vmlab.py up NAME [--variant uefi|bios]    start a VM (creates + personalizes it on first use)
    vmlab.py down NAME [--hard]               stop it (ACPI power button, then quit)
    vmlab.py ssh NAME [CMD...]                ssh over the harness path (host -> mgmt0)
    vmlab.py scp NAME SRC... DST              copy; prefix guest paths with ':' (e.g. :/tmp/x)
    vmlab.py push NAME LOCALDIR GUESTDIR      tar a directory into the guest (sudo, replaces GUESTDIR)
    vmlab.py reset NAME                       QMP system_reset (hard reset button)
    vmlab.py poweroff NAME [--hard]           ACPI power-off, or --hard: power cut (QEMU stays, WoL/poweron wakes it)
    vmlab.py poweron NAME                     power on a powered-off VM (what a WoL packet does)
    vmlab.py link NAME mgmt|lan up|down       plug/unplug a NIC cable (QMP set_link)
    vmlab.py wait-boot NAME [--timeout S] [--until ssh|multi-user|REGEX]
    vmlab.py console-tail NAME [-n N] [--all-boots] [-f]
    vmlab.py inject NAME FAULT [key=val...]   inject a failure (list: vmlab.py faults)
    vmlab.py classify NAME [--since-boot N]   summarize what the serial log shows
    vmlab.py snapshot NAME TAG / restore NAME TAG / snapshots NAME
    vmlab.py status / list / faults / destroy NAME
    vmlab.py lan-ssh NAME on|off              lab-only: allow/deny SSH from the LAN subnet in ufw
"""

import argparse
import hashlib
import http.server
import json
import os
import re
import selectors
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
GUEST_DIR = HERE / "guest"
HOME = Path(os.environ.get("VMLAB_HOME", Path.home() / "vmlab-recovery"))
CACHE = HOME / "cache"
KEYS = HOME / "keys"
BASE = HOME / "base"
VMS = HOME / "vms"
LANDIR = HOME / "lan"
HUB_SOCK = LANDIR / "hub.sock"

UBUNTU_RELEASE = os.environ.get("VMLAB_UBUNTU", "26.04")
IMG_BASE_URL = os.environ.get(
    "VMLAB_IMG_URL", f"https://cloud-images.ubuntu.com/releases/{UBUNTU_RELEASE}/release/")
IMG_NAME = f"ubuntu-{UBUNTU_RELEASE}-server-cloudimg-amd64.img"

OVMF_CODE = Path(os.environ.get("VMLAB_OVMF_CODE", "/usr/share/OVMF/OVMF_CODE_4M.fd"))
OVMF_VARS = Path(os.environ.get("VMLAB_OVMF_VARS", "/usr/share/OVMF/OVMF_VARS_4M.fd"))

GUEST_USER = "lab"
LAN_PREFIX = "192.168.77."          # made-up private LAN
LAN_CIDR = LAN_PREFIX + "0/24"
MGMT_MAC = "52:54:00:00:00:01"      # same in every VM: each VM has its own slirp network
VARIANTS = ("uefi", "bios")

# Serial patterns used to describe how a boot went. Order matters for "stage".
SERIAL_MARKERS = [
    ("grub_menu", r"GNU GRUB\s+version|Advanced options for Ubuntu"),
    ("grub_error", r"\berror: [^\n]*(file|magic|premature|not found|load|invalid)"),
    ("kernel_start", r"Linux version \d+\.\d+"),
    ("initramfs_unpack_failed", r"Initramfs unpacking failed|junk in compressed archive|ramdisk.*(error|corrupt)"),
    ("initrd_systemd", r"Reached target [^\n]*(initrd|Initrd)|dracut-initqueue|Running in initrd|Running in initial RAM disk"),
    ("initrd_device_wait", r"A start job is running for /dev/disk/by-uuid/|Job dev-disk-by\\x2duuid.*timed out|Could not boot|devexists"),
    ("dracut_emergency", r"Entering emergency mode|dracut Emergency Shell|Starting Dracut Emergency Shell|Generating \"/run/initramfs/rdsosreport.txt\""),
    ("switch_root", r"Switching root\.|initrd-switch-root"),
    ("emergency_mode", r"You are in emergency mode|Entering emergency mode|Reached target [^\n]*Emergency Mode|emergency\.target"),
    ("cannot_open_console", r"Cannot open access to console, the root account is locked"),
    ("dependency_failed", r"Dependency failed for [^\n]*"),
    ("multi_user", r"Reached target [^\n]*[Mm]ulti-[Uu]ser"),
    ("login_prompt", r"\blogin: "),
    ("kernel_panic", r"Kernel panic - not syncing[^\n]*"),
    ("soft_lockup", r"watchdog: BUG: soft lockup|rcu_sched self-detected stall|rcu: INFO: rcu_preempt"),
    ("watchdog_open", r"Using hardware watchdog|Watchdog running with a (hardware )?timeout"),
]
ANSI_RE = re.compile(r"\x1b\[[0-9;:?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(\x07|\x1b\\)|\x1b[()][A-Za-z0-9]|\x1b[=>78MDEc]|\r")


def log(msg):
    print(f"[vmlab {time.strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def die(msg, code=1):
    log("error: " + msg)
    sys.exit(code)


def run(cmd, check=True, capture=False, **kw):
    if capture:
        kw.setdefault("stdout", subprocess.PIPE)
        kw.setdefault("stderr", subprocess.STDOUT)
        kw.setdefault("text", True)
    return subprocess.run(cmd, check=check, **kw)


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def port_free(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime())


# --------------------------------------------------------------------------------------------
# keys


def ensure_keys():
    KEYS.mkdir(parents=True, exist_ok=True)
    for name in ("harness_ed25519", "peer_ed25519"):
        k = KEYS / name
        if not k.exists():
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"vmlab-{name}", "-f", str(k)])
    return KEYS / "harness_ed25519", KEYS / "peer_ed25519"


# --------------------------------------------------------------------------------------------
# VM state


def vmdir(name):
    return VMS / name


def load_state(name, must=True):
    p = vmdir(name) / "state.json"
    if not p.exists():
        if must:
            die(f"no VM named {name} (vmlab.py up {name})")
        return None
    return json.loads(p.read_text())


def save_state(st):
    p = vmdir(st["name"]) / "state.json"
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, indent=2))
    tmp.replace(p)


def all_states():
    out = []
    if VMS.exists():
        for d in sorted(VMS.iterdir()):
            if (d / "state.json").exists():
                out.append(json.loads((d / "state.json").read_text()))
    return out


def pid_alive(pid):
    if not pid:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # zombie check
    try:
        return Path(f"/proc/{pid}/stat").read_text().split()[2] != "Z"
    except OSError:
        return False


def qemu_pid(name):
    p = vmdir(name) / "qemu.pid"
    if p.exists():
        try:
            pid = int(p.read_text().strip())
        except ValueError:
            return None
        return pid if pid_alive(pid) else None
    return None


def is_running(name):
    return qemu_pid(name) is not None


def dir_running(d):
    """Is the VM whose directory is d running (works for VMs of other $VMLAB_HOMEs too)?"""
    try:
        return pid_alive(int((d / "qemu.pid").read_text().strip()))
    except (OSError, ValueError):
        return False


def remove_vm_dir(d):
    """Delete a (stopped) VM's directory and the overlay in $VMLAB_OVERLAY_DIR its disk.qcow2 links to."""
    disk = d / "disk.qcow2"
    if disk.is_symlink():
        disk.resolve().unlink(missing_ok=True)
    shutil.rmtree(d, ignore_errors=True)


def base_users(variants):
    """Directories of the VMs whose disks (and snapshots) are qcow2 overlays on BASE/<variant>.qcow2, for the given
    variants: this home's VMs and those of every sibling home sharing this base/ (parallel.py lanes symlink it)."""
    if not BASE.exists():
        return []
    real = os.path.realpath(BASE)
    homes = {HOME.resolve()}
    try:
        siblings = list(HOME.parent.iterdir())
    except OSError:
        siblings = []
    # os.path: no PermissionError from other people's directories next to the lab home (often ~)
    homes |= {h.resolve() for h in siblings
              if os.path.exists(h / "base") and os.path.realpath(h / "base") == real}
    users = []
    for h in sorted(homes):
        vms = h / "vms"
        for d in sorted(vms.iterdir()) if vms.is_dir() else []:
            try:
                st = json.loads((d / "state.json").read_text())
            except (OSError, ValueError):
                continue
            if st.get("index", 0) > 0 and st.get("variant") in variants:  # index 0: build's own VMs
                users.append(d)
    return users


def create_vm(name, variant, base_dir=BASE, extra_disks=None, personalize=True):
    if variant not in VARIANTS:
        die(f"variant must be one of {VARIANTS}")
    base_img = base_dir / f"{variant}.qcow2"
    if not base_img.exists():
        die(f"base image {base_img} missing: run vmlab.py build first")
    d = vmdir(name)
    d.mkdir(parents=True, exist_ok=True)
    used = {s.get("index") for s in all_states()}
    idx = next(i for i in range(1, 200) if i not in used)
    run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(base_img), str(d / "disk.qcow2")])
    if variant == "uefi":
        shutil.copyfile(base_dir / "uefi-vars.fd", d / "vars.fd")
    st = {
        "name": name, "variant": variant, "index": idx,
        "cpus": 2, "mem": 2048,
        "ssh_port": free_port(),
        "lan_mac": f"52:54:00:77:00:{idx:02x}",
        "lan_ip": f"{LAN_PREFIX}{10 + idx}",
        "lan_nic": "e1000e",
        "watchdog_action": "reset",
        "disk": str(d / "disk.qcow2"),
        "extra_disks": extra_disks or [],
        "smbios_serial": None,
        "personalized": not personalize,
        "created": now_iso(),
    }
    save_state(st)
    return st


def qemu_cmd(st):
    d = vmdir(st["name"])
    cmd = [
        "qemu-system-x86_64", "-name", f"vmlab-{st['name']}",
        "-machine", "q35,accel=kvm", "-cpu", "host", "-smp", str(st["cpus"]), "-m", str(int(os.environ.get("VMLAB_MEM") or st["mem"])),
        "-display", "none", "-monitor", "none", "-parallel", "none", "-no-shutdown",
        "-pidfile", str(d / "qemu.pid"),
        "-qmp", f"unix:{d}/qmp-ev.sock,server=on,wait=off",
        "-qmp", f"unix:{d}/qmp.sock,server=on,wait=off",
    ]
    if st["variant"] == "uefi":
        cmd += ["-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={OVMF_CODE}",
                "-drive", f"if=pflash,format=raw,unit=1,file={d / 'vars.fd'}"]
    cmd += ["-drive", f"file={st['disk']},if=none,id=disk0,format=qcow2,discard=unmap",
            "-device", "virtio-blk-pci,drive=disk0,serial=vmlab-root,bootindex=1"]
    for i, ed in enumerate(st.get("extra_disks", []), start=1):
        cmd += ["-drive", f"file={ed['path']},if=none,id=disk{i},format=qcow2,discard=unmap",
                "-device", f"virtio-blk-pci,drive=disk{i},serial={ed['serial']}"]
    hostfwd = f"hostfwd=tcp:127.0.0.1:{st['ssh_port']}-:22"
    cmd += ["-netdev", f"user,id=mgmt,{hostfwd}",
            "-device", f"virtio-net-pci,netdev=mgmt,mac={MGMT_MAC},romfile="]
    if st.get("lan_nic"):
        cmd += ["-netdev", f"stream,id=lan,server=off,addr.type=unix,addr.path={HUB_SOCK},reconnect-ms=1000",
                "-device", f"{st['lan_nic']},netdev=lan,mac={st['lan_mac']},romfile="]
    cmd += ["-device", "i6300esb", "-action", f"watchdog={st.get('watchdog_action', 'reset')}",
            "-device", "pvpanic", "-action", "panic=none"]
    if st.get("smbios_serial"):
        cmd += ["-smbios", f"type=1,serial={st['smbios_serial']}"]
    # ttyS1: harness-only root console (autologin getty, see guest/finalize.sh); ttyS0: the real console.
    cmd += ["-chardev", f"socket,id=ser1,path={d}/console.sock,server=on,wait=off,logfile={d}/console.log,logappend=on",
            "-chardev", f"socket,id=ser0,path={d}/serial.sock,server=on,wait=on",
            "-serial", "chardev:ser0", "-serial", "chardev:ser1"]
    return cmd


# --------------------------------------------------------------------------------------------
# QMP


class QMP:
    def __init__(self, path, timeout=10):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(timeout)
        self.sock.connect(str(path))
        self.f = self.sock.makefile("rwb")
        self._read()  # greeting
        self.cmd("qmp_capabilities")

    def _read(self):
        line = self.f.readline()
        if not line:
            raise ConnectionError("QMP closed")
        return json.loads(line)

    def cmd(self, execute, **args):
        msg = {"execute": execute}
        if args:
            msg["arguments"] = args
        self.f.write((json.dumps(msg) + "\n").encode())
        self.f.flush()
        while True:
            r = self._read()
            if "return" in r:
                return r["return"]
            if "error" in r:
                raise RuntimeError(f"QMP {execute}: {r['error']}")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def qmp(vm, execute, **args):   # not `name`: QMP commands take a `name` argument (set_link)
    q = QMP(vmdir(vm) / "qmp.sock")
    try:
        return q.cmd(execute, **args)
    finally:
        q.close()


def vm_status(name):
    if not is_running(name):
        return "stopped"
    try:
        return qmp(name, "query-status")["status"]
    except Exception as e:  # noqa: BLE001
        return f"unknown({e})"


def power_on(name):
    """What a WoL packet does to a powered-off box: reset + run."""
    status = vm_status(name)
    if status in ("shutdown", "paused"):
        qmp(name, "system_reset")
        qmp(name, "cont")
        event_log(name, {"event": "VMLAB_POWER_ON", "from": status})
        return True
    return False


def event_log(name, ev):
    ev = dict(ev)
    ev.setdefault("ts", time.time())
    with open(vmdir(name) / "events.jsonl", "a") as f:
        f.write(json.dumps(ev) + "\n")


def read_events(name, since=0.0):
    p = vmdir(name) / "events.jsonl"
    out = []
    if p.exists():
        for line in p.read_text().splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("ts", 0) >= since:
                out.append(ev)
    return out


# --------------------------------------------------------------------------------------------
# supervisor: owns QEMU, splits the serial console into one file per boot, logs QMP events


def supervise(name):
    st = load_state(name)
    d = vmdir(name)
    serial_dir = d / "serial"
    serial_dir.mkdir(exist_ok=True)
    for s in ("serial.sock", "qmp.sock", "qmp-ev.sock", "console.sock"):
        try:
            (d / s).unlink()
        except FileNotFoundError:
            pass
    (d / "qemu.pid").unlink(missing_ok=True)
    cmd = qemu_cmd(st)
    (d / "qemu.cmd").write_text(shlex.join(cmd) + "\n")
    qlog = open(d / "qemu.log", "ab")
    proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=qlog, stderr=qlog)
    (d / "supervisor.pid").write_text(str(os.getpid()))

    def connect(path, deadline):
        while time.time() < deadline:
            if proc.poll() is not None:
                return None
            if path.exists():
                s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    s.connect(str(path))
                    return s
                except OSError:
                    s.close()
            time.sleep(0.05)
        return None

    ser = connect(d / "serial.sock", time.time() + 30)   # QEMU blocks until this connects (wait=on)
    ev_sock = connect(d / "qmp-ev.sock", time.time() + 30)
    if not ser or not ev_sock:
        print("supervisor: QEMU did not come up; see qemu.log", flush=True)
        if proc.poll() is None:
            proc.kill()
        return 1
    ev_sock.sendall(b'{"execute":"qmp_capabilities"}\n')

    existing = boot_logs(name, 0)
    boot_no = existing[-1][0] if existing else 0
    all_log = open(d / "serial.log", "ab", buffering=0)

    def new_boot(reason):
        nonlocal boot_no, cur
        boot_no += 1
        if cur:
            cur.close()
        path = serial_dir / f"boot-{boot_no:03d}.log"
        cur = open(path, "ab", buffering=0)
        marker = f"\n===== vmlab boot {boot_no} ({reason}) {now_iso()} =====\n".encode()
        all_log.write(marker)
        tmp = d / "current-boot.tmp"
        tmp.write_text(json.dumps({"boot": boot_no, "path": str(path), "started": time.time(), "reason": reason}))
        tmp.replace(d / "current-boot.json")
        event_log(name, {"event": "VMLAB_BOOT", "boot": boot_no, "reason": reason})

    cur = None
    new_boot("power-on")
    sel = selectors.DefaultSelector()
    sel.register(ser, selectors.EVENT_READ, "serial")
    sel.register(ev_sock, selectors.EVENT_READ, "qmp")
    qbuf = b""
    while True:
        if proc.poll() is not None:
            break
        for key, _ in sel.select(timeout=1.0):
            try:
                data = key.fileobj.recv(65536)
            except OSError:
                data = b""
            if not data:
                sel.unregister(key.fileobj)
                continue
            if key.data == "serial":
                cur.write(data)
                all_log.write(data)
            else:
                qbuf += data
                while b"\n" in qbuf:
                    line, qbuf = qbuf.split(b"\n", 1)
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    if "event" in msg:
                        ev = {"event": msg["event"], "ts": time.time(), "data": msg.get("data", {})}
                        event_log(name, ev)
                        # Some resets come in pairs (e.g. SeaBIOS after a guest reboot): only start a new boot
                        # file once the current one has output.
                        if msg["event"] == "RESET" and cur.tell() > 0:
                            new_boot("reset:" + str(msg.get("data", {}).get("reason", "?")))
        if not sel.get_map():
            proc.wait()
            break
    event_log(name, {"event": "VMLAB_QEMU_EXIT", "code": proc.returncode})
    (d / "qemu.pid").unlink(missing_ok=True)
    return 0


# --------------------------------------------------------------------------------------------
# LAN hub: a dumb Ethernet hub over QEMU's stream netdev (4-byte big-endian length + frame).
# It also stands in for the NIC's Wake-on-LAN logic: a magic packet for a powered-off VM's LAN
# MAC powers that VM on.


def lan_hub(idle_exit=600):
    LANDIR.mkdir(parents=True, exist_ok=True)
    HUB_SOCK.unlink(missing_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(str(HUB_SOCK))
    srv.listen(32)
    (LANDIR / "hub.pid").write_text(str(os.getpid()))
    hlog = open(LANDIR / "hub.log", "a", buffering=1)
    sel = selectors.DefaultSelector()
    sel.register(srv, selectors.EVENT_READ, None)
    bufs = {}
    last_client = time.time()

    def hlogw(m):
        hlog.write(f"{now_iso()} {m}\n")

    def magic_target(frame):
        i = frame.find(b"\xff" * 6)
        while i != -1:
            body = frame[i + 6:i + 6 + 96]
            if len(body) == 96 and body == body[:6] * 16:
                return ":".join(f"{b:02x}" for b in body[:6])
            i = frame.find(b"\xff" * 6, i + 1)
        return None

    def on_magic(mac):
        for st in all_states():
            if st.get("lan_mac", "").lower() == mac:
                try:
                    woke = power_on(st["name"])
                    hlogw(f"WoL magic packet for {mac} ({st['name']}): {'powered on' if woke else 'already on'}")
                except Exception as e:  # noqa: BLE001
                    hlogw(f"WoL for {st['name']} failed: {e}")
                return
        hlogw(f"WoL magic packet for unknown MAC {mac}")

    hlogw("hub started")
    while True:
        events = sel.select(timeout=5)
        if len(bufs) == 0 and time.time() - last_client > idle_exit:
            hlogw("no clients, exiting")
            break
        for key, _ in events:
            if key.fileobj is srv:
                c, _ = srv.accept()
                c.setblocking(False)
                sel.register(c, selectors.EVENT_READ, "client")
                bufs[c] = b""
                hlogw(f"client connected ({len(bufs)} total)")
                continue
            c = key.fileobj
            try:
                data = c.recv(262144)
            except (BlockingIOError, InterruptedError):
                continue
            except OSError:
                data = b""
            if not data:
                sel.unregister(c)
                bufs.pop(c, None)
                c.close()
                last_client = time.time()
                hlogw(f"client left ({len(bufs)} total)")
                continue
            bufs[c] += data
            while len(bufs[c]) >= 4:
                (n,) = struct.unpack(">I", bufs[c][:4])
                if len(bufs[c]) < 4 + n:
                    break
                frame = bufs[c][4:4 + n]
                bufs[c] = bufs[c][4 + n:]
                pkt = struct.pack(">I", n) + frame
                for other in list(bufs):
                    if other is not c:
                        try:
                            other.sendall(pkt)
                        except (BlockingIOError, OSError):
                            pass  # a full or dead port drops the frame, like a real hub
                mac = magic_target(frame)
                if mac:
                    threading.Thread(target=on_magic, args=(mac,), daemon=True).start()
    srv.close()
    HUB_SOCK.unlink(missing_ok=True)
    (LANDIR / "hub.pid").unlink(missing_ok=True)


def ensure_hub():
    LANDIR.mkdir(parents=True, exist_ok=True)
    pidf = LANDIR / "hub.pid"
    if pidf.exists():
        try:
            if pid_alive(int(pidf.read_text())) and HUB_SOCK.exists():
                return
        except ValueError:
            pass
    with open(LANDIR / "hub.out", "ab") as out:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_hub"], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    deadline = time.time() + 10
    while time.time() < deadline and not HUB_SOCK.exists():
        time.sleep(0.05)


# --------------------------------------------------------------------------------------------
# start / stop


def start(name):
    st = load_state(name)
    if is_running(name):
        return st
    if not port_free(st["ssh_port"]):
        st["ssh_port"] = free_port()
        save_state(st)
    if st.get("lan_nic"):
        ensure_hub()
    d = vmdir(name)
    with open(d / "supervisor.log", "ab") as out:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "_supervise", name], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=out, stderr=out)
    deadline = time.time() + 30
    while time.time() < deadline:
        if is_running(name) and (d / "qmp.sock").exists():
            return st
        time.sleep(0.1)
    die(f"{name}: QEMU did not start; see {d}/qemu.log and supervisor.log")


def stop(name, hard=False, timeout=60):
    if not is_running(name):
        return
    pid = qemu_pid(name)
    if not hard:
        try:
            if vm_status(name) == "running":
                qmp(name, "system_powerdown")
                deadline = time.time() + timeout
                while time.time() < deadline and vm_status(name) == "running":
                    time.sleep(0.5)
        except Exception:  # noqa: BLE001
            pass
    try:
        qmp(name, "quit")
    except Exception:  # noqa: BLE001
        if pid:
            os.kill(pid, signal.SIGTERM)
    deadline = time.time() + 15
    while time.time() < deadline and pid_alive(pid):
        time.sleep(0.1)
    if pid_alive(pid):
        os.kill(pid, signal.SIGKILL)
    sp = vmdir(name) / "supervisor.pid"
    if sp.exists():
        try:
            spid = int(sp.read_text())
            deadline = time.time() + 5
            while time.time() < deadline and pid_alive(spid):
                time.sleep(0.1)
        except ValueError:
            pass


def maybe_stop_hub():
    if any(is_running(s["name"]) for s in all_states()):
        return
    pidf = LANDIR / "hub.pid"
    if pidf.exists():
        try:
            os.kill(int(pidf.read_text()), signal.SIGTERM)
        except (ValueError, ProcessLookupError):
            pass
        pidf.unlink(missing_ok=True)
        HUB_SOCK.unlink(missing_ok=True)


# --------------------------------------------------------------------------------------------
# ssh


def ssh_base(st, user=GUEST_USER, timeout=5):
    key, _ = ensure_keys()
    return ["ssh", "-i", str(key), "-p", str(st["ssh_port"]),
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
            "-o", f"ConnectTimeout={timeout}", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=5",
            "-o", "ServerAliveCountMax=3", f"{user}@127.0.0.1"]


def ssh(name, cmd, check=True, capture=True, timeout=None, input=None, conn_timeout=5):
    st = load_state(name)
    argv = ssh_base(st, timeout=conn_timeout) + ([cmd] if isinstance(cmd, str) else [shlex.join(cmd)])
    kw = {}
    if capture:
        kw = {"stdout": subprocess.PIPE, "stderr": subprocess.STDOUT, "text": True}
    try:
        r = subprocess.run(argv, check=False, timeout=timeout, input=input, **kw)
    except subprocess.TimeoutExpired:
        if check:
            raise
        return subprocess.CompletedProcess(argv, 124, "timeout")
    if check and r.returncode != 0:
        raise RuntimeError(f"ssh {name} {cmd!r} -> {r.returncode}: {(r.stdout or '')[-2000:]}")
    return r


def ssh_ok(name, timeout=12):
    try:
        r = ssh(name, "true", check=False, timeout=timeout, conn_timeout=5)
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def guest_script(name, script_path, env=None, timeout=1800, check=True):
    """Run a local shell script inside the guest as root (stdin), with env vars."""
    envs = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in (env or {}).items())
    return ssh(name, f"sudo env {envs} bash -s", input=Path(script_path).read_text(), timeout=timeout, check=check)


def guest_sh(name, script, timeout=600, check=True):
    return ssh(name, "sudo bash -s", input=script, timeout=timeout, check=check)


def push_dir(name, local, remote):
    st = load_state(name)
    tar = subprocess.Popen(["tar", "-C", str(local), "--exclude=.git", "-czf", "-", "."], stdout=subprocess.PIPE)
    r = subprocess.run(ssh_base(st) + [f"sudo rm -rf {shlex.quote(remote)} && sudo mkdir -p {shlex.quote(remote)} "
                                       f"&& sudo tar -C {shlex.quote(remote)} -xzf -"], stdin=tar.stdout)
    tar.wait()
    if r.returncode or tar.returncode:
        die(f"push to {name} failed")


# --------------------------------------------------------------------------------------------
# serial log helpers


def current_boot(name):
    p = vmdir(name) / "current-boot.json"
    if p.exists():
        return json.loads(p.read_text())
    return {"boot": 0, "path": None, "started": 0}


def boot_logs(name, since_boot=1):
    """[(boot number, path)] in boot order (numeric: boot-1000.log comes after boot-999.log)."""
    d = vmdir(name) / "serial"
    out = []
    if d.exists():
        for p in d.glob("boot-*.log"):
            try:
                n = int(p.stem.split("-")[1])
            except (IndexError, ValueError):
                continue
            if n >= since_boot:
                out.append((n, p))
    return sorted(out)


def clean_serial(raw):
    return ANSI_RE.sub("", raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw)


def boot_text(name, boot):
    p = vmdir(name) / "serial" / f"boot-{boot:03d}.log"
    return clean_serial(p.read_bytes()) if p.exists() else ""


def classify_text(text):
    found = {}
    for key, pat in SERIAL_MARKERS:
        m = re.search(pat, text)
        if m:
            found[key] = m.group(0)[:200]
    cmdline = re.findall(r"Command line: ([^\n]*)", text)
    kver = re.findall(r"Linux version (\S+)", text)
    stage = "no_output"
    for key in ("grub_menu", "grub_error", "kernel_start", "initramfs_unpack_failed", "initrd_systemd",
                "initrd_device_wait", "dracut_emergency", "switch_root", "emergency_mode", "multi_user",
                "login_prompt", "kernel_panic"):
        if key in found:
            stage = key
    # A panic or emergency shell trumps an earlier healthy marker in the same boot log.
    if "kernel_panic" in found:
        stage = "kernel_panic"
    elif "emergency_mode" in found and "multi_user" not in found:
        stage = "emergency_mode" if "switch_root" in found else "dracut_emergency"
    elif "dracut_emergency" in found and "switch_root" not in found:
        stage = "dracut_emergency"
    elif "initrd_device_wait" in found and "switch_root" not in found:
        stage = "initrd_device_wait"
    return {"stage": stage, "markers": found, "kernel": kver[-1] if kver else None,
            "cmdline": cmdline[-1] if cmdline else None, "bytes": len(text)}


def classify(name, since_boot=None):
    cb = current_boot(name)
    since = since_boot if since_boot is not None else cb["boot"]
    boots = []
    for n, p in boot_logs(name, since):
        c = classify_text(clean_serial(p.read_bytes()))
        c["boot"] = n
        c["log"] = str(p)
        boots.append(c)
    return boots


def tail_text(text, n=40):
    lines = [ln for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines[-n:])


# --------------------------------------------------------------------------------------------
# waiting


def wait_boot(name, timeout=300, until="ssh", since_boot=None, quiet=False):
    """Wait for ssh (default), 'multi-user', or a serial REGEX in boots >= since_boot. Returns dict."""
    t0 = time.time()
    since = since_boot if since_boot is not None else current_boot(name)["boot"]
    pat = None
    if until not in ("ssh", "multi-user"):
        pat = re.compile(until)
    while time.time() - t0 < timeout:
        if not is_running(name):
            return {"ok": False, "reason": "qemu-exited", "elapsed": time.time() - t0}
        text = "\n".join(clean_serial(p.read_bytes()) for _, p in boot_logs(name, since))
        if until == "multi-user" and re.search(SERIAL_MARKERS_DICT["multi_user"], text):
            return {"ok": True, "elapsed": time.time() - t0}
        if pat and pat.search(text):
            return {"ok": True, "elapsed": time.time() - t0}
        if until == "ssh" and ssh_ok(name):
            return {"ok": True, "elapsed": time.time() - t0}
        time.sleep(1)
    res = {"ok": False, "reason": "timeout", "elapsed": time.time() - t0, "classify": classify(name, since)}
    if not quiet:
        log(f"{name}: wait-boot timed out after {timeout}s")
    return res


SERIAL_MARKERS_DICT = dict(SERIAL_MARKERS)


def reboot_guest(name, timeout=300):
    """Clean reboot via ssh; returns the boot number of the new boot after waiting for ssh."""
    before = current_boot(name)["boot"]
    ssh(name, "sudo systemctl reboot", check=False, timeout=15)
    deadline = time.time() + 120
    while time.time() < deadline and current_boot(name)["boot"] == before:
        time.sleep(0.5)
    r = wait_boot(name, timeout=timeout, since_boot=before + 1)
    if not r["ok"]:
        die(f"{name}: did not come back after reboot: {r}")
    return current_boot(name)["boot"]


# --------------------------------------------------------------------------------------------
# build


class SeedServer:
    """Serves a NoCloud seed over HTTP to the VM (QEMU slirp maps 10.0.2.2 to host loopback)."""

    def __init__(self, files):
        self.files = files

        outer = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                key = self.path.lstrip("/").split("?")[0]
                if key in outer.files:
                    body = outer.files[key].encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def fetch_image():
    CACHE.mkdir(parents=True, exist_ok=True)
    sums = CACHE / "SHA256SUMS"
    img = CACHE / IMG_NAME
    log(f"fetching {IMG_BASE_URL}SHA256SUMS")
    with urllib.request.urlopen(IMG_BASE_URL + "SHA256SUMS", timeout=60) as r:
        sums.write_bytes(r.read())
    want = None
    for line in sums.read_text().splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == IMG_NAME:
            want = parts[0]
    if not want:
        die(f"{IMG_NAME} not listed in SHA256SUMS")

    def sha(p):
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()

    if img.exists() and sha(img) == want:
        log(f"{IMG_NAME} cached, sha256 ok")
        return img
    log(f"downloading {IMG_NAME}")
    tmp = img.with_suffix(".part")
    with urllib.request.urlopen(IMG_BASE_URL + IMG_NAME, timeout=60) as r, open(tmp, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    got = sha(tmp)
    if got != want:
        die(f"sha256 mismatch for {IMG_NAME}: got {got}, want {want}")
    tmp.replace(img)
    log("sha256 ok")
    return img


def builder_userdata(pubkey):
    return f"""#cloud-config
hostname: labbuild
users:
  - name: {GUEST_USER}
    gecos: vmlab test user
    groups: [adm, sudo]
    shell: /bin/bash
    sudo: "ALL=(ALL) NOPASSWD:ALL"
    lock_passwd: true
    ssh_authorized_keys:
      - {pubkey}
ssh_pwauth: false
disable_root: true
package_update: false
"""


def cmd_build(args):
    variants = [v.strip() for v in args.variants.split(",") if v.strip()]
    # Every VM disk and snapshot is a qcow2 overlay on base/<variant>.qcow2 by path: replacing that file under
    # them corrupts them silently, so they go first (destroy, or --force here).
    users = base_users(variants)
    if users and not args.force:
        die("these VMs are overlays on the base image(s) a build replaces, so they would silently break: "
            + ", ".join(str(d) for d in users) + ". Destroy them first (vmlab.py destroy NAME), or run build "
            "with --force to destroy them.")
    for d in users:
        if d.parent == VMS and is_running(d.name):
            stop(d.name, hard=True)
        if dir_running(d):
            die(f"{d} is running in another lab home; stop it there first")
        remove_vm_dir(d)
        log(f"destroyed {d} (it was built on the old base image)")
    img = fetch_image()
    harness_key, _ = ensure_keys()
    pub = (harness_key.with_suffix(".pub")).read_text().strip()
    BASE.mkdir(parents=True, exist_ok=True)
    work = HOME / "build"
    work.mkdir(parents=True, exist_ok=True)
    bname = "_builder"
    if load_state(bname, must=False):
        stop(bname, hard=True)
        shutil.rmtree(vmdir(bname))
    # builder = the stock cloud image (UEFI) + one blank target disk per variant
    d = vmdir(bname)
    d.mkdir(parents=True)
    run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(img), str(d / "disk.qcow2"), "20G"])
    shutil.copyfile(OVMF_VARS, d / "vars.fd")
    extra = []
    for v in variants:
        tgt = work / f"{v}.qcow2"
        tgt.unlink(missing_ok=True)
        run(["qemu-img", "create", "-q", "-f", "qcow2", str(tgt), f"{args.disk_gb}G"])
        extra.append({"path": str(tgt), "serial": f"tgt{v}"})
    seed = SeedServer({"meta-data": "instance-id: vmlab-builder\nlocal-hostname: labbuild\n",
                       "user-data": builder_userdata(pub), "vendor-data": ""})
    st = {"name": bname, "variant": "uefi", "index": 0, "cpus": max(2, min(8, os.cpu_count() or 2)), "mem": 4096,
          "ssh_port": free_port(), "lan_mac": "52:54:00:77:00:00", "lan_ip": None, "lan_nic": None,
          "watchdog_action": "none", "disk": str(d / "disk.qcow2"), "extra_disks": extra,
          "smbios_serial": f"ds=nocloud;s=http://10.0.2.2:{seed.port}/", "personalized": True, "created": now_iso()}
    save_state(st)
    t0 = time.time()
    try:
        start(bname)
        log("builder booting (stock cloud image + cloud-init seed)")
        r = wait_boot(bname, timeout=600)
        if not r["ok"]:
            die(f"builder did not boot: {r}")
        log(f"builder up in {time.time() - t0:.0f}s; recording stock image facts")
        facts = ssh(bname, "sudo bash -s", input=(GUEST_DIR / "image-facts.sh").read_text(), timeout=300).stdout
        (BASE / "stock-image-facts.txt").write_text(facts)
        ssh(bname, "sudo cloud-init status --wait >/dev/null 2>&1 || true", check=False, timeout=600)
        ssh(bname, "mkdir -p /tmp/vmlab-guest", timeout=30)
        for f in GUEST_DIR.iterdir():
            subprocess.run(ssh_base(st) + [f"cat > /tmp/vmlab-guest/{f.name}"], input=f.read_bytes(), check=True)
        for v in variants:
            log(f"building target disk for variant {v} (this installs packages; several minutes)")
            r = ssh(bname, f"sudo bash /tmp/vmlab-guest/build-target.sh {v} /dev/disk/by-id/virtio-tgt{v}",
                    check=False, timeout=3600)
            (BASE / f"build-{v}.log").write_text(r.stdout)
            if r.returncode != 0:
                die(f"build-target {v} failed (exit {r.returncode}); see {BASE / f'build-{v}.log'}:\n"
                    + tail_text(r.stdout, 30))
        ssh(bname, "sudo poweroff", check=False, timeout=15)
    finally:
        seed.close()
        stop(bname, hard=False, timeout=60)
    log(f"target disks built in {time.time() - t0:.0f}s; finalizing each on its own firmware")
    for v in variants:
        finalize_variant(v, work / f"{v}.qcow2")
        (work / f"{v}.qcow2").unlink(missing_ok=True)  # the work disk, now compressed into base/
    try:
        work.rmdir()
    except OSError:
        pass
    shutil.rmtree(vmdir(bname), ignore_errors=True)
    maybe_stop_hub()
    log(f"build done in {time.time() - t0:.0f}s: {', '.join(str(BASE / (v + '.qcow2')) for v in variants)}")


def finalize_variant(variant, disk):
    """First boot of a freshly built target on its own firmware: hostonly dracut, GRUB, ufw, watchdog."""
    name = f"_final-{variant}"
    if load_state(name, must=False):
        stop(name, hard=True)
        shutil.rmtree(vmdir(name))
    d = vmdir(name)
    d.mkdir(parents=True)
    if variant == "uefi":
        shutil.copyfile(OVMF_VARS, d / "vars.fd")
    st = {"name": name, "variant": variant, "index": 0, "cpus": 2, "mem": 2048, "ssh_port": free_port(),
          "lan_mac": "52:54:00:77:00:00", "lan_ip": None, "lan_nic": "e1000e", "watchdog_action": "none",
          "disk": str(disk), "extra_disks": [], "smbios_serial": None, "personalized": True, "created": now_iso()}
    save_state(st)
    t0 = time.time()
    try:
        start(name)
        r = wait_boot(name, timeout=600)
        if not r["ok"]:
            die(f"{variant} target did not boot on first start: {json.dumps(r, indent=1)[:3000]}")
        log(f"{variant}: first boot ok in {time.time() - t0:.0f}s; running finalize.sh")
        r = guest_script(name, GUEST_DIR / "finalize.sh", env={"VMLAB_VARIANT": variant, "LAN_CIDR": LAN_CIDR},
                         check=False, timeout=1800)
        (BASE / f"finalize-{variant}.log").write_text(r.stdout)
        if r.returncode != 0:
            die(f"finalize {variant} failed; see {BASE / f'finalize-{variant}.log'}:\n" + tail_text(r.stdout, 30))
        # Prove the finalized image reboots cleanly with its own (hostonly) initramfs before we bless it.
        b = reboot_guest(name, timeout=300)
        facts = ssh(name, "sudo bash -s", input=(GUEST_DIR / "image-facts.sh").read_text(), timeout=300).stdout
        (BASE / f"{variant}-facts.txt").write_text(facts)
        wd = ssh(name, "systemctl show -p WatchdogDevice -p WatchdogLastPingTimestamp --value", check=False).stdout
        if "/dev/watchdog" not in wd:
            die(f"{variant}: systemd is not pinging a hardware watchdog after reboot ({wd.strip()!r})")
        log(f"{variant}: rebooted fine (boot {b}); powering off")
        ssh(name, "sudo poweroff", check=False, timeout=15)
        stop(name, timeout=90)
    except BaseException:
        stop(name, hard=True)  # never leave a half-finalized VM running
        raise
    out = BASE / f"{variant}.qcow2"
    run(["qemu-img", "convert", "-O", "qcow2", "-c", str(disk), str(out) + ".tmp"])
    os.replace(str(out) + ".tmp", out)
    if variant == "uefi":
        shutil.copyfile(d / "vars.fd", BASE / "uefi-vars.fd")
    shutil.copytree(d / "serial", BASE / f"finalize-{variant}-serial", dirs_exist_ok=True)
    shutil.rmtree(d, ignore_errors=True)
    (BASE / f"{variant}.json").write_text(json.dumps({"built": now_iso(), "image": IMG_NAME}, indent=2))


# --------------------------------------------------------------------------------------------
# personalize (first `up` of a new VM): identity, LAN address, peer key, then snapshot "clean"


def personalize(name):
    st = load_state(name)
    _, peer_key = ensure_keys()
    peers = " ".join(f"{s['lan_ip']}={s['name']}" for s in all_states() if s.get("lan_ip") and s["index"] > 0)
    env = {"VM_NAME": name, "LAN_MAC": st["lan_mac"], "LAN_IP": st["lan_ip"], "LAN_PREFIXLEN": "24",
           "PEERS": peers, "PEER_KEY_B64": __import__("base64").b64encode(peer_key.read_bytes()).decode(),
           "PEER_PUB": peer_key.with_suffix(".pub").read_text().strip()}
    r = guest_script(name, GUEST_DIR / "personalize.sh", env=env, check=False, timeout=300)
    (vmdir(name) / "personalize.log").write_text(r.stdout)
    if r.returncode != 0:
        die(f"personalize {name} failed:\n{tail_text(r.stdout, 30)}")
    reboot_guest(name)
    ssh(name, "sudo poweroff", check=False, timeout=15)
    stop(name, timeout=90)
    st["personalized"] = True
    save_state(st)
    snapshot(name, "clean")
    log(f"{name}: personalized, snapshot 'clean' saved")


def refresh_hosts(name):
    """Tell a running VM about all current lab peers (names -> LAN IPs)."""
    peers = [f"{s['lan_ip']} {s['name']}" for s in all_states() if s.get("lan_ip") and s["index"] > 0]
    script = ("sed -i '/# vmlab-peer$/d' /etc/hosts\n" +
              "".join(f"echo '{p}  # vmlab-peer' >> /etc/hosts\n" for p in peers))
    guest_sh(name, script, timeout=30, check=False)


# --------------------------------------------------------------------------------------------
# snapshots


def backing_chain(path):
    """Resolved paths of every image a qcow2 image reads through (its backing file, that one's, ...)."""
    r = run(["qemu-img", "info", "-U", "--backing-chain", "--output=json", str(path)], check=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if r.returncode != 0:
        die(f"qemu-img info {path} failed: {r.stderr.strip()[-500:]}")
    return [Path(img["filename"]).resolve() for img in json.loads(r.stdout)[1:]]


def snapshot(name, tag):
    if is_running(name):
        die(f"{name} is running; snapshots are taken with the VM down (vmlab.py down {name})")
    d = vmdir(name)
    sd = d / "snapshots" / tag
    old = sd / "disk.qcow2"
    if old.exists():
        # The VM's disk after `restore NAME TAG` (and a snapshot taken from it) is an overlay backed by this file:
        # replacing it would make them read through the new file and silently corrupt them.
        others = [d / "disk.qcow2"] + [p for p in (d / "snapshots").glob("*/disk.qcow2") if p != old]
        users = [p for p in others if p.exists() and old.resolve() in backing_chain(p)]
        if users:
            die(f"{name}: snapshot {tag} is the backing file of {', '.join(str(p) for p in users)}, so it can't be "
                f"overwritten; save under another tag, or restore a different snapshot first")
    sd.mkdir(parents=True, exist_ok=True)
    # written next to the old one, then renamed over it, so a failed copy never leaves a half snapshot
    tmp = sd / "disk.qcow2.new"
    run(["cp", "--sparse=always", str((d / "disk.qcow2").resolve()), str(tmp)])
    os.replace(tmp, sd / "disk.qcow2")
    if (d / "vars.fd").exists():
        shutil.copyfile(d / "vars.fd", sd / "vars.fd")
    (sd / "meta.json").write_text(json.dumps({"taken": now_iso()}))


def restore(name, tag):
    """The VM's disk becomes a fresh qcow2 overlay whose read-only backing file is the snapshot: instant and nearly
    no disk, whatever the filesystem (ext4 can't reflink, so a copy was a full copy). $VMLAB_OVERLAY_DIR (e.g. a
    tmpfs) holds the overlay; vms/NAME/disk.qcow2 is then a symlink to it."""
    if is_running(name):
        die(f"{name} is running; stop it first")
    d = vmdir(name)
    sd = d / "snapshots" / tag
    if not sd.exists():
        die(f"{name} has no snapshot {tag}")
    disk = d / "disk.qcow2"
    odir = os.environ.get("VMLAB_OVERLAY_DIR")
    target = Path(odir) / f"{HOME.name}-{name}.qcow2" if odir else disk
    if odir:
        Path(odir).mkdir(parents=True, exist_ok=True)
    for p in {disk, target}:
        if p.is_symlink() or p.exists():
            p.unlink()
    rotate_serial(d)
    run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str((sd / "disk.qcow2").resolve()),
         str(target)])
    if odir:
        disk.symlink_to(target)
    if (sd / "vars.fd").exists():
        shutil.copyfile(sd / "vars.fd", d / "vars.fd")


def rotate_serial(d):
    """A restored disk starts a new history: its serial logs start again at boot 1, so a log of the disk's previous
    life is never read as one of its boots. The previous logs are kept once, in serial-before-restore/."""
    prev = d / "serial-before-restore"
    shutil.rmtree(prev, ignore_errors=True)
    prev.mkdir(parents=True)
    for n in ("serial", "serial.log", "current-boot.json"):
        if (d / n).exists():
            os.replace(d / n, prev / n)


# --------------------------------------------------------------------------------------------
# commands


def cmd_up(args):
    name = args.name
    st = load_state(name, must=False)
    if st is None:
        st = create_vm(name, args.variant or "uefi")
        log(f"{name}: created ({st['variant']}, LAN {st['lan_ip']}, ssh port {st['ssh_port']})")
    elif args.variant and args.variant != st["variant"]:
        die(f"{name} exists with variant {st['variant']} (destroy it first)")
    if args.watchdog_action:
        st["watchdog_action"] = args.watchdog_action
        save_state(st)
    was_running = is_running(name)
    start(name)
    if not was_running:
        log(f"{name}: started (qemu pid {qemu_pid(name)})")
    if args.no_wait:
        return
    r = wait_boot(name, timeout=args.timeout)
    if not r["ok"]:
        die(f"{name}: not reachable over ssh after {args.timeout}s: {json.dumps(r.get('classify'), indent=1)}")
    if not st.get("personalized"):
        log(f"{name}: first start, personalizing")
        personalize(name)
        start(name)
        r = wait_boot(name, timeout=args.timeout)
        if not r["ok"]:
            die(f"{name}: not reachable after personalize")
    for other in all_states():  # every running lab VM learns every name
        if other["index"] > 0 and (other["name"] == name or is_running(other["name"])):
            refresh_hosts(other["name"])
    log(f"{name}: up, ssh ok ({r['elapsed']:.0f}s)")


def cmd_down(args):
    for name in args.names:
        stop(name, hard=args.hard)
        log(f"{name}: down")
    maybe_stop_hub()


def cmd_status(args):
    rows = []
    for st in all_states():
        n = st["name"]
        cb = current_boot(n)
        rows.append({"name": n, "variant": st["variant"], "status": vm_status(n), "lan_ip": st.get("lan_ip"),
                     "ssh_port": st["ssh_port"], "boot": cb.get("boot"), "watchdog_action": st.get("watchdog_action")})
    if getattr(args, "json", False):
        print(json.dumps(rows, indent=2))
        return
    for r in rows:
        print(f"{r['name']:<16} {r['variant']:<5} {r['status']:<12} lan={r['lan_ip'] or '-':<15} "
              f"ssh=127.0.0.1:{r['ssh_port']:<6} boot#{r['boot']} watchdog={r['watchdog_action']}")
    hub = LANDIR / "hub.pid"
    print(f"lan hub: {'running pid ' + hub.read_text() if hub.exists() else 'stopped'}")


def cmd_ssh(args):
    st = load_state(args.name)
    argv = ssh_base(st, timeout=args.connect_timeout)
    if args.cmd:
        argv.append(shlex.join(args.cmd) if len(args.cmd) > 1 else args.cmd[0])
    else:
        argv.insert(1, "-t")
    os.execvp(argv[0], argv)


def cmd_scp(args):
    st = load_state(args.name)
    key, _ = ensure_keys()
    conv = [f"{GUEST_USER}@127.0.0.1{p}" if p.startswith(":") else p for p in args.paths]
    argv = ["scp", "-r", "-i", str(key), "-P", str(st["ssh_port"]), "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR", "-o", "BatchMode=yes"] + conv
    sys.exit(subprocess.call(argv))


def cmd_reset(args):
    qmp(args.name, "system_reset")
    log(f"{args.name}: hard reset")


def cmd_poweroff(args):
    if args.hard:
        qmp(args.name, "stop")
        event_log(args.name, {"event": "VMLAB_POWER_CUT"})
        log(f"{args.name}: power cut (paused; WoL or 'poweron' wakes it)")
    else:
        qmp(args.name, "system_powerdown")
        log(f"{args.name}: ACPI power button pressed")


def cmd_poweron(args):
    log(f"{args.name}: {'powered on' if power_on(args.name) else 'already on (status ' + vm_status(args.name) + ')'}")


def cmd_link(args):
    qmp(args.name, "set_link", name=args.nic, up=(args.state == "up"))
    event_log(args.name, {"event": "VMLAB_LINK", "nic": args.nic, "up": args.state == "up"})
    log(f"{args.name}: {args.nic} link {args.state}")


def cmd_wait_boot(args):
    since = args.since_boot
    r = wait_boot(args.name, timeout=args.timeout, until=args.until, since_boot=since)
    print(json.dumps(r, indent=2, default=str))
    sys.exit(0 if r["ok"] else 1)


def cmd_console_tail(args):
    name = args.name
    if args.all_boots:
        paths = [p for _, p in boot_logs(name, 1)]
    else:
        cb = current_boot(name)
        paths = [Path(cb["path"])] if cb.get("path") else []
    text = "".join(clean_serial(p.read_bytes()) for p in paths)
    print(tail_text(text, args.n))
    if args.follow and paths:
        f = open(paths[-1], "rb")
        f.seek(0, 2)
        try:
            while True:
                data = f.read()
                if data:
                    sys.stdout.write(clean_serial(data))
                    sys.stdout.flush()
                else:
                    time.sleep(0.5)
                    cb = current_boot(name)
                    if cb.get("path") and Path(cb["path"]) != Path(f.name):
                        f = open(cb["path"], "rb")
        except KeyboardInterrupt:
            pass


def cmd_classify(args):
    print(json.dumps(classify(args.name, args.since_boot), indent=2))


def cmd_inject(args):
    import faults
    kv = dict(a.split("=", 1) for a in args.params)
    res = faults.inject(args.name, args.fault, **kv)
    print(json.dumps(res, indent=2))


def cmd_faults(args):
    import faults
    for name, f in faults.FAULTS.items():
        print(f"{name:<28} reboot={'yes' if f.reboot else 'no ':<3}  {f.doc.splitlines()[0]}")


def cmd_snapshot(args):
    snapshot(args.name, args.tag)
    log(f"{args.name}: snapshot {args.tag} saved")


def cmd_restore(args):
    restore(args.name, args.tag)
    log(f"{args.name}: restored {args.tag}")


def cmd_snapshots(args):
    sd = vmdir(args.name) / "snapshots"
    for p in sorted(sd.iterdir()) if sd.exists() else []:
        print(p.name)


def cmd_destroy(args):
    for name in args.names:
        stop(name, hard=True)
        remove_vm_dir(vmdir(name))
        log(f"{name}: destroyed")
    maybe_stop_hub()


def cmd_push(args):
    push_dir(args.name, args.local, args.remote)
    log(f"pushed {args.local} -> {args.name}:{args.remote}")


def cmd_lan_ssh(args):
    if args.state == "on":
        script = f"ufw allow in on lan0 from {LAN_CIDR} to any port 22 proto tcp comment 'vmlab lab-only lan ssh'"
    else:
        script = f"ufw delete allow in on lan0 from {LAN_CIDR} to any port 22 proto tcp || true"
    print(guest_sh(args.name, script).stdout)


def main(argv=None):
    p = argparse.ArgumentParser(prog="vmlab.py", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("build")
    a.add_argument("--variants", default="uefi,bios")
    a.add_argument("--disk-gb", type=int, default=10)
    a.add_argument("--force", action="store_true", help="destroy the VMs built on the base images it replaces")
    a.set_defaults(fn=cmd_build)

    a = sub.add_parser("up")
    a.add_argument("name")
    a.add_argument("--variant", choices=VARIANTS)
    a.add_argument("--timeout", type=int, default=300)
    a.add_argument("--no-wait", action="store_true")
    a.add_argument("--watchdog-action", choices=["reset", "shutdown", "poweroff", "pause", "debug", "none",
                                                 "inject-nmi"])
    a.set_defaults(fn=cmd_up)

    a = sub.add_parser("down")
    a.add_argument("names", nargs="+")
    a.add_argument("--hard", action="store_true")
    a.set_defaults(fn=cmd_down)

    for n in ("status", "list"):
        a = sub.add_parser(n)
        a.add_argument("--json", action="store_true")
        a.set_defaults(fn=cmd_status)

    a = sub.add_parser("ssh")
    a.add_argument("name")
    a.add_argument("cmd", nargs=argparse.REMAINDER)
    a.add_argument("--connect-timeout", type=int, default=5)
    a.set_defaults(fn=cmd_ssh)

    a = sub.add_parser("scp")
    a.add_argument("name")
    a.add_argument("paths", nargs="+")
    a.set_defaults(fn=cmd_scp)

    a = sub.add_parser("push")
    a.add_argument("name")
    a.add_argument("local")
    a.add_argument("remote")
    a.set_defaults(fn=cmd_push)

    for n, fn in (("reset", cmd_reset), ("poweron", cmd_poweron)):
        a = sub.add_parser(n)
        a.add_argument("name")
        a.set_defaults(fn=fn)

    a = sub.add_parser("poweroff")
    a.add_argument("name")
    a.add_argument("--hard", action="store_true")
    a.set_defaults(fn=cmd_poweroff)

    a = sub.add_parser("link")
    a.add_argument("name")
    a.add_argument("nic", choices=["mgmt", "lan"])
    a.add_argument("state", choices=["up", "down"])
    a.set_defaults(fn=cmd_link)

    a = sub.add_parser("wait-boot")
    a.add_argument("name")
    a.add_argument("--timeout", type=int, default=300)
    a.add_argument("--until", default="ssh")
    a.add_argument("--since-boot", type=int)
    a.set_defaults(fn=cmd_wait_boot)

    a = sub.add_parser("console-tail")
    a.add_argument("name")
    a.add_argument("-n", type=int, default=40)
    a.add_argument("--all-boots", action="store_true")
    a.add_argument("-f", "--follow", action="store_true")
    a.set_defaults(fn=cmd_console_tail)

    a = sub.add_parser("classify")
    a.add_argument("name")
    a.add_argument("--since-boot", type=int)
    a.set_defaults(fn=cmd_classify)

    a = sub.add_parser("inject")
    a.add_argument("name")
    a.add_argument("fault")
    a.add_argument("params", nargs="*", help="key=value")
    a.set_defaults(fn=cmd_inject)

    a = sub.add_parser("faults")
    a.set_defaults(fn=cmd_faults)

    for n, fn in (("snapshot", cmd_snapshot), ("restore", cmd_restore)):
        a = sub.add_parser(n)
        a.add_argument("name")
        a.add_argument("tag")
        a.set_defaults(fn=fn)

    a = sub.add_parser("snapshots")
    a.add_argument("name")
    a.set_defaults(fn=cmd_snapshots)

    a = sub.add_parser("destroy")
    a.add_argument("names", nargs="+")
    a.set_defaults(fn=cmd_destroy)

    a = sub.add_parser("lan-ssh")
    a.add_argument("name")
    a.add_argument("state", choices=["on", "off"])
    a.set_defaults(fn=cmd_lan_ssh)

    a = sub.add_parser("_supervise")
    a.add_argument("name")
    a.set_defaults(fn=lambda a: sys.exit(supervise(a.name)))

    a = sub.add_parser("_hub")
    a.set_defaults(fn=lambda a: lan_hub())

    args = p.parse_args(argv)
    args.fn(args)


sys.path.insert(0, str(HERE))

if __name__ == "__main__":
    main()
