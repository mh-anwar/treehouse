#!/usr/bin/env python3
"""Install a machine from the USB installer image in a virtual computer, and look at the result (docs/nixos.md section 9).

    nix shell --inputs-from . nixpkgs#qemu_kvm nixpkgs#openssh -c python3 nix/tests/install-vm.py --image treehouse-installer.iso \\
        [--sha256 SUM] [--source github:OWNER/REPO/COMMIT] [--clock 2019-03-01] [--only refuse,named,install] [--work DIR]

It needs KVM, the internet and about 35 GB of disk, so it isn't a Nix check. The stick is made from the image by treehouse-stick, as
a person's agent does it, and is a USB drive in a UEFI computer whose firmware prefers USB, also after the installation:

  refuse   two drives that hold data: it stops with TH-14 and neither drive gets a single write
  named    the same two drives, one of them named by the plan: that one is announced (TH-15), and the test ends before it is erased
  install  one drive with an old system on it: installed without a key press, restarted into the new machine although the stick is
           still in, set up as far as a person is needed (TH-52), the coding agents there, the stick without its secrets; then a
           reset, and the stick starts the machine instead of touching it (TH-24)

--clock starts the computer with a wrong time. --source installs that instead of the newest stable release. Progress and the
screens (PNG) end up in the work folder."""
import argparse
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STICK = os.path.join(ROOT, "nix", "tools", "treehouse-stick")
GB = 10**9
WIFI_PASSWORD = "test-net-password"


class Wrong(Exception):
    pass


def say(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def check(ok, what):
    say(("ok    " if ok else "WRONG ") + what)
    if not ok:
        raise Wrong(what)


class Computer:
    def __init__(self, work, name, stick, drives, clock=""):
        self.dir = os.path.join(work, name)
        os.makedirs(self.dir)
        self.serial, self.qmp, self.shots = os.path.join(self.dir, "serial.log"), os.path.join(work, f"{name}.qmp"), 0
        share = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(shutil.which("qemu-system-x86_64")))), "share", "qemu")
        nvram = os.path.join(self.dir, "nvram.fd")
        shutil.copyfile(os.path.join(share, "edk2-i386-vars.fd"), nvram)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        cmd = ["qemu-system-x86_64", "-machine", "q35,accel=kvm", "-global", "ICH9-LPC.noreboot=false", "-cpu", "host",
               "-smp", str(min(4, os.cpu_count() or 2)), "-m", "6144",
               "-drive", f"if=pflash,format=raw,readonly=on,file={share}/edk2-x86_64-code.fd", "-drive", f"if=pflash,format=raw,file={nvram}",
               "-device", "qemu-xhci", "-drive", f"file={stick},if=none,id=stick,format=raw,cache=unsafe",
               "-device", "usb-storage,drive=stick,removable=on,serial=STICK0001,bootindex=1",
               "-netdev", f"user,id=n0,hostfwd=tcp:127.0.0.1:{self.port}-:22", "-device", "virtio-net-pci,netdev=n0,romfile=",
               "-serial", f"file:{self.serial}", "-qmp", f"unix:{self.qmp},server,nowait", "-display", "none", "-vga", "std"]
        for i, (path, fmt, serial) in enumerate(drives):
            cmd += ["-drive", f"file={path},if=none,id=d{i},format={fmt},cache=unsafe,discard=unmap",
                    "-device", f"ide-hd,drive=d{i},bus=ide.{i},serial={serial},model=Test Drive,bootindex={i + 2}"]
        if clock:
            cmd += ["-rtc", f"base={clock}T03:00:00,clock=vm"]
        self.log = open(os.path.join(self.dir, "qemu.log"), "w")
        self.p = subprocess.Popen(cmd, stdout=self.log, stderr=subprocess.STDOUT)
        self.seen = 0

    def ask(self, command, **arguments):
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(30)
            s.connect(self.qmp)
            f = s.makefile("rw")
            f.readline()
            for c in ({"execute": "qmp_capabilities"}, {"execute": command, "arguments": arguments}):
                f.write(json.dumps(c) + "\n")
                f.flush()
                while "event" in (r := json.loads(f.readline())):
                    pass
        return r

    def shot(self, name):
        self.shots += 1
        path = os.path.join(self.dir, f"{self.shots:02}-{name}.png")
        try:
            self.ask("screendump", filename=path, format="png")
        except (OSError, ValueError):
            pass

    def states(self):
        """Every state the installer has shown so far, as data from the serial port."""
        out = []
        if os.path.exists(self.serial):
            with open(self.serial, errors="replace") as f:
                for m in re.finditer(r"treehouse-state (\{.*\})\s*$", f.read(), re.M):
                    out.append(json.loads(m.group(1)))
        return out

    def wait_code(self, codes, minutes):
        """Until the installer shows one of these. Anything broken, or waiting for a person, ends the wait."""
        end = time.time() + minutes * 60
        while time.time() < end:
            if self.p.poll() is not None:
                raise Wrong(f"the virtual computer stopped (see {self.dir}/qemu.log)")
            new = self.states()[self.seen:]
            for st in new:
                self.seen += 1
                if st["code"] != getattr(self, "last", None):
                    self.last = st["code"]
                    say(f"screen: {st['code']} ({st['kind']})" + (f", erased: {st['erased']}" if st["erased"] else ""))
                    time.sleep(1)
                    self.shot(st["code"])
                if st["code"] in codes:
                    return st
                if st["kind"] == "broken" or st["code"] in ("TH-13", "TH-14", "TH-16", "TH-17", "TH-19", "TH-25"):
                    raise Wrong(f"the installer stopped at {st['code']}, not {' or '.join(codes)}: {st['data']}")
            time.sleep(2)
        self.shot("timeout")
        raise Wrong(f"no {' or '.join(codes)} within {minutes} minutes")

    def ssh(self, command, timeout=60):
        return subprocess.run(["ssh", "-p", str(self.port), "-i", self.key, "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                               "-o", "LogLevel=ERROR", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", "ada@127.0.0.1", command],
                              capture_output=True, text=True, errors="replace", timeout=timeout, stdin=subprocess.DEVNULL)

    def wait_ssh(self, minutes, not_boot=""):
        end = time.time() + minutes * 60
        while time.time() < end:
            try:
                r = self.ssh("cat /proc/sys/kernel/random/boot_id", 20)
                if r.returncode == 0 and r.stdout.strip() != not_boot:
                    return r.stdout.strip()
            except subprocess.TimeoutExpired:
                pass
            time.sleep(5)
        self.shot("no-ssh")
        raise Wrong(f"the machine didn't answer over SSH within {minutes} minutes")

    def off(self):
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait()
        self.log.close()


def make_stick(a, name, *more):
    out = os.path.join(a.work, f"{name}.img")
    secret = os.path.join(a.work, "wifi")
    with open(secret, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        f.write(WIFI_PASSWORD)
    subprocess.run([sys.executable, STICK, "--dir", os.path.join(a.work, "maker"), "file", "--image", a.image, "--out", out, "--host", "oakbox",
                    "--owner", "ada", "--keys", a.key + ".pub", "--zone", "America/Toronto", "--passwordless-sudo", "--wifi", "Test net",
                    "--wifi-password-file", secret, *(["--source", a.source] if a.source else []), *more], check=True)
    return out


def used_drive(a, name, size=80 * GB):
    """A drive that holds data: something at the start and, on a system from long ago, further in."""
    path = os.path.join(a.work, name)
    with open(path, "wb") as f:
        f.truncate(size)
        for off in (0, size // 201 * 9 // 4096 * 4096):
            f.seek(off)
            f.write(b"somebody's files " * 600)
    return path


def refuse(a):
    drives = [used_drive(a, "old1.img"), used_drive(a, "old2.img")]
    before = [os.stat(d) for d in drives]
    stick = make_stick(a, "stick-refuse")
    c = Computer(a.work, "refuse", stick, [(drives[0], "raw", "OLDDRIVE1234"), (drives[1], "raw", "OLDDRIVE5678")])
    try:
        st = c.wait_code(["TH-14"], 10)
        check(st["erased"] is None and len(st["data"]["drives"]) == 2, "two drives with data: it asks, and lists both")
        check(not any("empty" in d for d in st["data"]["drives"]), "neither is called empty, though they have no partitions")
        time.sleep(90)          # longer than the announcement before an erase
        check(c.states()[-1]["code"] == "TH-14", "it goes on asking")
    finally:
        c.off()
    after = [os.stat(d) for d in drives]
    check([(s.st_mtime_ns, s.st_blocks) for s in before] == [(s.st_mtime_ns, s.st_blocks) for s in after], "neither drive was written to")
    os.unlink(stick)
    named(a, drives) if "named" in a.only else None


def named(a, drives):
    stick = make_stick(a, "stick-named", "--drive", "Test Drive:5678")
    before = os.stat(drives[0])
    c = Computer(a.work, "named", stick, [(drives[0], "raw", "OLDDRIVE1234"), (drives[1], "raw", "OLDDRIVE5678")])
    try:
        st = c.wait_code(["TH-15"], 15)
        check(len(st["data"]["drives"]) == 1 and "5678" in st["data"]["drives"][0], "the drive of the plan is announced, and only that one")
        check("OLDDRIVE" not in json.dumps(st), "the whole serial number is not on the screen")
    finally:
        c.off()
    check(os.stat(drives[0]).st_mtime_ns == before.st_mtime_ns, "the other drive was not written to")
    os.unlink(stick)


def contains_answer(path):
    """Keep memory bounded alongside the 6 GiB guest, including matches across chunk boundaries."""
    marker = WIFI_PASSWORD.encode()
    carry = b""
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            data = carry + chunk
            if marker in data:
                return True
            carry = data[1 - len(marker):]
    return False


def install(a):
    drive = used_drive(a, "drive.img")
    stick = make_stick(a, "stick", "--drive", "Test Drive:1234")
    check(contains_answer(stick), "the answers are on the stick")
    c = Computer(a.work, "install", stick, [(drive, "raw", "NEWDRIVE1234")], a.clock)
    c.key = a.key
    try:
        c.wait_code(["TH-20"], 20)
        st = c.wait_code(["TH-23"], a.minutes)
        check("Test Drive" in (st["erased"] or ""), "the screen says which drive was erased")
        check(not contains_answer(stick), "the stick holds no secret any more")
        c.shot("restart")
        boot = c.wait_ssh(15)
        say("the machine started from its own drive, with the stick still in")
        look_at(c, a)
        say("a reset, with the stick still in")
        seen = c.seen = len(c.states())
        c.ask("system_reset")
        st = c.wait_code(["TH-24"], 10)
        check(st["erased"] is None and len(c.states()) > seen, "the stick starts the machine and touches nothing")
        c.wait_ssh(15, boot)
        say("ok    the machine is back")
    finally:
        c.off()


def look_at(c, a):
    def out(command, timeout=60):
        r = c.ssh(command, timeout)
        return r.stdout.strip()
    check(out("hostname") == "oakbox", "its name")
    check(out("readlink /etc/localtime").endswith("America/Toronto"), "its time zone")
    off = abs(int(out("date +%s")) - time.time())
    check(off < 300, f"its clock is right ({off:.0f} s off)")
    commit = re.search(r"/([0-9a-f]{40})$", a.source or "")
    if commit:
        check(out("cat /etc/treehouse/version") == commit.group(1)[:7], "it runs exactly the version that is tested")
    check(out("sudo stat -c %a /etc/sharedbox/wifi/wpa_supplicant.conf") == "600", "the Wi-Fi password is root's alone")
    # written so that it doesn't find itself: sudo puts every command into the log
    found = out(f"sudo grep -rlE '{WIFI_PASSWORD[:-1]}[{WIFI_PASSWORD[-1]}]' /etc /var/log /var/lib /run/treehouse /home /root 2>/dev/null").split()
    check(found == ["/etc/sharedbox/wifi/wpa_supplicant.conf"], f"and nowhere else ({', '.join(found)})")
    newer = out("sudo find /etc/ssh /var/lib/treehouse/initrd -name 'ssh_host_*_key' -printf '%T@ %p\\n'").splitlines()
    began = c.states()[0]["updated"]
    check(len(newer) >= 2 and all(float(x.split()[0]) > 1.7e9 for x in newer), f"SSH host keys made for this machine ({len(newer)}, {began})")
    want = {"Set up": "done", "Internet": "done", "Tailscale": "your turn", "Coding agents": "done"}
    end, last, steps = time.time() + 45 * 60, None, {}
    while time.time() < end:
        try:
            st = json.loads(out("treehouse-screen --json") or "{}")
        except (ValueError, subprocess.TimeoutExpired):
            st = {}
        steps = dict(map(tuple, st.get("steps", [])))
        if st and (st["code"], steps) != last:
            last = (st["code"], steps)
            say(f"screen: {st['code']} ({st['kind']}) {steps}")
            c.shot(st["code"])
        if st.get("code") == "TH-52" and all(steps.get(k) == v for k, v in want.items()):
            break
        time.sleep(15)
    else:
        say(out("journalctl -b -u treehouse-setup -u treehouse-tools-first -u treehouse-first-start --no-pager | tail -60"))
        raise Wrong(f"the first start got no further than {last}")
    say("ok    set up as far as it goes without a person; the coding agents are there")
    check(re.fullmatch(r"https://login\.tailscale\.com/a/\w+", st["data"].get("link", "")), "a link to sign in to Tailscale")
    tty = out("sudo cat /dev/vcs1")
    check("TH-52" in tty and "oakbox login:" in tty, "the login screen shows it, with the prompt below")
    check("Started" not in tty and "ada" not in tty.lower().split(), "and nothing else, no account name")
    check(out("systemctl is-active boot-complete.target") == "active", "the first start passed the health gate")
    failed = out("systemctl --failed --plain --no-legend")
    check(failed == "", f"no service failed ({failed or 'none'})")
    agents = json.loads(out("cat /var/lib/sharedbox/tools.json"))["agents"]
    check(agents and all(v["current"] for v in agents.values()), f"every coding agent has a version ({', '.join(sorted(agents))})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--image", required=True)
    ap.add_argument("--sha256", default="", help="the image has to be exactly this one")
    ap.add_argument("--source", default="")
    ap.add_argument("--clock", default="")
    ap.add_argument("--only", default="refuse,named,install")
    ap.add_argument("--minutes", type=int, default=75, help="for the installation itself")
    ap.add_argument("--work", default="install-test")
    a = ap.parse_args()
    a.image, a.work, a.only = os.path.abspath(a.image), os.path.abspath(a.work), a.only.split(",")
    os.makedirs(a.work)
    a.key = os.path.join(a.work, "key")
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "ada@laptop", "-f", a.key], check=True)
    began = time.time()
    try:
        if a.sha256:
            h = hashlib.sha256()
            with open(a.image, "rb") as f:
                while b := f.read(1 << 22):
                    h.update(b)
            check(h.hexdigest() == a.sha256, f"the image is {a.sha256[:16]}...")
        if "refuse" in a.only:
            refuse(a)
        if "install" in a.only:
            install(a)
    except Wrong as e:
        say(f"FAILED: {e}")
        return 1
    finally:
        for f in os.listdir(a.work):        # tens of GB; what is worth keeping is in the folders
            if f.endswith(".img"):
                os.unlink(os.path.join(a.work, f))
    say(f"passed in {(time.time() - began) / 60:.0f} minutes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
