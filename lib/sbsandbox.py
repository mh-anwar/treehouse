"""The mounts of a program that runs here for another machine (sbroute, sbbrowser). Light: a browser waits for it."""

import os


def system_argv(host, uid):
    """bubblewrap with this machine's system read-only, and none of its homes, processes or sockets."""
    keep = {"home", "tmp", "proc", "dev", "run", "root", "lost+found", "mnt", "media", "boot", "srv"}
    a = ["bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--hostname", host,
         "--unshare-user", "--uid", str(int(uid)), "--gid", "100", "--new-session"]
    for n in sorted(os.listdir("/")):
        p = "/" + n
        if n in keep:
            continue
        a += ["--symlink", os.readlink(p), p] if os.path.islink(p) else ["--ro-bind", p, p] if os.path.isdir(p) else []
    a += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/home", "--tmpfs", "/var/tmp"]
    for p in ("/run/current-system", "/run/booted-system", "/run/systemd/resolve", "/run/treehouse-bin", "/run/opengl-driver"):
        a += ["--ro-bind-try", p, p]
    return a
