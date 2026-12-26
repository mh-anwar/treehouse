"""treehouse-stick on this system's own drives: makes a virtual drive (a file the system treats as a disk), writes a small image to it
the way an agent does (look, plan, make) and reads the drive back. Never touches a real drive. .github/workflows/stick.yml runs it
on macOS, Windows and Linux; by hand it needs root (macOS), an administrator (Windows) or sudo without a password (Linux)."""
import json
import os
import re
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_stick import TOOL, key, small_image, ts  # noqa: E402

SIZE = 64 << 20


def run(*cmd, **kw):
    r = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if r.returncode:
        sys.exit(f"{cmd} failed:\n{r.stdout}\n{r.stderr}")
    return r.stdout


def diskpart(*lines):
    return run("diskpart", input="\n".join(lines) + "\n")


def attach(d):
    """(the drive, how to take it away again)"""
    if ts.MAC:
        f = os.path.join(d, "drive.dmg")
        run("hdiutil", "create", "-size", "64m", "-layout", "NONE", f)
        dev = run("hdiutil", "attach", "-nomount", f).split()[0]
        return dev, lambda: subprocess.run(["hdiutil", "detach", "-force", dev], capture_output=True)   # gone when it was ejected
    if ts.WINDOWS:
        f = os.path.join(d, "drive.vhdx")
        diskpart(f'create vdisk file="{f}" maximum=64 type=fixed', "attach vdisk")
        n = run("powershell", "-NoProfile", "-Command", f"(Get-DiskImage -ImagePath '{f}').Number").strip()
        return f"\\\\.\\PhysicalDrive{int(n)}", lambda: diskpart(f'select vdisk file="{f}"', "detach vdisk")
    f = os.path.join(d, "drive.img")
    with open(f, "wb") as fh:
        fh.truncate(SIZE)
    dev = run("sudo", "-n", "losetup", "--find", "--show", f).strip()
    return dev, lambda: run("sudo", "-n", "losetup", "-d", dev)


def read_back(dev, n, d):
    if ts.MAC:          # ejecting takes a virtual drive away; its file has the same bytes
        with open(os.path.join(d, "drive.dmg"), "rb") as f:
            return f.read(n)
    if ts.WINDOWS:
        fd = os.open(dev, os.O_RDONLY | os.O_BINARY)
        try:
            return ts.full_read(fd, 0, n)
        finally:
            os.close(fd)
    return subprocess.run(["sudo", "-n", "head", "-c", str(n), dev], capture_output=True, check=True).stdout


def main():
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) if sys.version_info >= (3, 10) else tempfile.TemporaryDirectory() as d:
        image, keys, data = os.path.join(d, "i.iso"), os.path.join(d, "k.pub"), small_image()
        with open(image, "wb") as f:
            f.write(data)
        with open(keys, "w") as f:
            f.write(key())
        dev, detach = attach(d)
        try:
            env = {**os.environ, "TREEHOUSE_STICK_DIR": os.path.join(d, "work")}

            def tool(*args, ok=True, **more):
                r = subprocess.run([sys.executable, TOOL, *args], capture_output=True, text=True, env={**env, **more})
                if (r.returncode == 0) != ok:
                    sys.exit(f"treehouse-stick {args} ended with {r.returncode}:\n{r.stdout}\n{r.stderr}")
                return r.stdout
            seen = json.loads(tool("look", "--json"))
            assert dev not in [s["dev"] for s in seen["sticks"]], "a drive that isn't a USB stick is never offered"
            answers = ["--host", "oakbox", "--owner", "ada", "--keys", keys, "--zone", "Europe/Berlin", "--image", image]
            tool("plan", "--stick", dev, *answers, ok=False)
            allow = {"TREEHOUSE_STICK_TEST_DRIVE": dev}
            plan = json.loads(tool("plan", "--stick", dev, *answers, "--json", **allow))
            tool("make", "--go", "0" * 8, ok=False, **allow)
            assert not read_back(dev, 1 << 20, d).strip(b"\0"), "nothing is written without the go of this plan"
            print(tool("make", "--go", plan["go"], **allow))
            got = read_back(dev, len(data), d)
            place, size = ts.answers_place(lambda o, n: got[o:o + n])
            assert got[:place] + got[place + size:] == data[:place] + data[place + size:], "the image is on the drive"
            assert json.loads(got[place:place + size])["host"] == "oakbox", "and the answers are in it"
            assert re.search("done", tool("status"))
            print(f"ok: {sys.platform}, {dev}")
        finally:
            detach()


if __name__ == "__main__":
    main()
