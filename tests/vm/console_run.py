#!/usr/bin/env python3
"""Run a shell command in a lab VM over its root console on ttyS1 (console.sock), for when the VM's network is
broken and SSH can't get in. Lab-only (the console exists only in vmlab images).

    VMLAB_HOME=... ./console_run.py NAME 'command' [--timeout 30]
"""
import argparse
import os
import re
import socket
import time
from pathlib import Path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name")
    ap.add_argument("cmd")
    ap.add_argument("--timeout", type=float, default=30)
    a = ap.parse_args()
    home = Path(os.environ.get("VMLAB_HOME", Path.home() / "vmlab-recovery"))
    s = socket.socket(socket.AF_UNIX)
    s.connect(str(home / "vms" / a.name / "console.sock"))
    s.settimeout(0.5)
    mark = f"__vmlab_{int(time.time())}__"
    s.sendall(b"\n")
    time.sleep(0.5)
    s.sendall(f"stty -echo cols 250; {a.cmd}; echo {mark}\n".encode())
    out = b""
    deadline = time.time() + a.timeout
    while time.time() < deadline and mark.encode() not in out.split(f"echo {mark}".encode())[-1]:
        try:
            chunk = s.recv(65536)
            if chunk:
                out += chunk
        except socket.timeout:
            pass
    text = out.decode(errors="replace")
    text = re.sub(r"\x1b\[[0-9;?]*[a-zA-Z]", "", text).replace("\r", "")
    body = text.split(f"echo {mark}")[-1].split(mark)[0]
    print(body.strip())


if __name__ == "__main__":
    main()
