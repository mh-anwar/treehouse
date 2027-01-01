"""Owner-only, one-shot T3 history transfer. This never touches a standby's live T3 home."""

import contextlib
import fcntl
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time

import sbbackupauto as backup
import sbcommon as sb
import sbt3snapshot as snapshot

LABEL = "user.treehouse.t3"
CHUNK = 1 << 20
BUSY = 75
DRILL_FAILED = 65


class Refused(Exception):
    pass


def _private(path):
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    if (path.resolve() != path or not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077
            or st.st_uid != os.geteuid()):
        raise Refused("The folder for saved histories must be private and belong to this account.")
    return path


def _verify(path, age):
    check = snapshot.inspect_copy(str(path), time.time(), age)
    if check["state"] != "ok":
        raise Refused(snapshot.REASONS[check["state"]])
    return check


def _space(folder, size):
    free, total = backup.free_total(str(folder))
    if free - size < backup.margin(total) // 2:
        raise Refused("There is too little free space for another T3 history.")


def _background_io():
    # The command owns this process. Never promote an already idle job.
    try:
        pid = str(os.getpid())
        current = subprocess.run(["ionice", "-p", pid], env={**os.environ, "LC_ALL": "C"},
                                 capture_output=True, timeout=2)
        if current.stdout.startswith((b"none:", b"best-effort:")):
            subprocess.run(["ionice", "-c", "2", "-n", "7", "-p", pid], capture_output=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass  # optional on machines without util-linux


def _yield_on_stalls():
    # Some NVMe schedulers ignore ionice. Leave gaps for foreground reads on
    # busy drives without adding more than a minute to the 30-minute transfer.
    left = 1500
    def step():
        nonlocal left
        if left and sb.read_psi("io", include_recent=True).get("full", 0) >= 25:
            left -= 1
            time.sleep(0.04)
    return step


def export(cfg, owner, machine, out):
    """Stream a self-contained database, including committed changes still in the live WAL."""
    slot = backup.site_copy(cfg, owner)
    if str(cfg.get("OWNER_SITE_T3") or "").strip() and not sb.owner_site_t3(cfg)[1]:
        raise Refused("The main machine's T3 home is not configured correctly.")
    src = Path(slot[1] if slot else owner.pw_dir) / backup.T3_DB
    if src.resolve() != src or not src.is_file() or src.stat().st_uid != owner.pw_uid:
        raise Refused("There is no owner T3 history to copy.")
    with tempfile.TemporaryDirectory(dir=owner.pw_dir, prefix=".t3-send-") as tmp:
        path = Path(tmp) / src.name
        if backup.copy_db(str(src), str(path), yield_io=_yield_on_stalls()):
            raise Refused("Could not save the T3 history for transfer.")
        _verify(path, 2 * sb.backup_every(cfg) * 3600)
        st = path.stat()
        digest = backup.sha(str(path))
        out.write(f"T3-1 {machine} {st.st_size} {st.st_mtime_ns} {digest}\n".encode())
        with path.open("rb") as source:
            shutil.copyfileobj(source, out, CHUNK)
        out.flush()


def _receive(stream, machine, file):
    fields = stream.readline(256).split()
    if len(fields) != 5 or fields[:2] != [b"T3-1", machine.encode()] or not all(v.isdigit() for v in fields[2:4]):
        raise Refused("The other machine did not send the requested history.")
    size, stamp = map(int, fields[2:4])
    if size <= 0 or not 0 < stamp < 2**63:
        raise Refused("The other machine sent an invalid history header.")
    _space(Path(file.name).parent, size)
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        block = stream.read(min(remaining, CHUNK))
        if not block:
            raise Refused("The transfer ended before the history arrived.")
        file.write(block)
        digest.update(block)
        remaining -= len(block)
    if stream.read(1) or digest.hexdigest().encode() != fields[4]:
        raise Refused("The received history did not match what the other machine sent.")
    file.flush()
    os.utime(file.name, ns=(stamp, stamp))
    # Store identity, time and checksum on the same inode so publication needs one rename.
    os.setxattr(file.name, LABEL, b" ".join((machine.encode(), fields[3], fields[4])))
    os.fsync(file.fileno())


def _checked(path, machine, age):
    result = _verify(path, age)
    expected = f"{machine} {path.stat().st_mtime_ns} {backup.sha(str(path))}".encode()
    if os.getxattr(path, LABEL) != expected:
        raise Refused("This history no longer matches the verified copy.")
    return result


def _thread_count(path):
    with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        return db.execute("SELECT count(*) FROM orchestration_v2_projection_threads").fetchone()[0]


def _continuity(old, new):
    """An equal row count can hide a reset. Compare identities without reading message bodies."""
    with contextlib.closing(sqlite3.connect(old.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("ATTACH DATABASE ? AS incoming", (new.as_uri() + "?mode=ro&immutable=1",))
        db.execute("PRAGMA query_only=ON")
        messages = "orchestration_v2_projection_messages"
        ids = any(row[1] == "message_id" for row in db.execute(f"PRAGMA main.table_info({messages})"))
        for table, columns in [("projection_projects", "project_id"),
                               ("orchestration_v2_projection_threads", "thread_id"),
                               (messages, "thread_id, role, message_id" if ids else "thread_id, role")]:
            if db.execute(f"""SELECT {columns} FROM main.{table}
                              EXCEPT SELECT {columns} FROM incoming.{table} LIMIT 1""").fetchone():
                raise Refused("The new copy is missing history. Kept the previous history.")
        if not ids and db.execute(f"""WITH a AS (SELECT thread_id, role, count(*) n FROM main.{messages} GROUP BY 1,2),
                                   b AS (SELECT thread_id, role, count(*) n FROM incoming.{messages} GROUP BY 1,2)
                               SELECT 1 FROM a JOIN b USING(thread_id, role) WHERE b.n < a.n LIMIT 1""").fetchone():
            raise Refused("The new copy is missing messages. Kept the previous history.")


def fetch(folder, machine, dest, age):
    remote = "box copies export " + machine
    if os.environ.get("SHAREDBOX_PRIMARY_SNAPSHOT") == "1":
        remote = "SHAREDBOX_PRIMARY_SNAPSHOT=1 " + remote
    cmd = ["timeout", "1800", "ssh", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
           "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
           "--", dest, remote]
    path = folder / "statev2.sqlite"
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        staged = Path(tmp) / path.name
        with staged.open("xb") as file, subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                           stderr=subprocess.DEVNULL) as proc:
            os.fchmod(file.fileno(), 0o600)
            try:
                _receive(proc.stdout, machine, file)
                if proc.wait():
                    raise Refused("The other machine did not finish sending its history.")
            finally:
                if proc.poll() is None:
                    proc.terminate()
        result = _checked(staged, machine, age)
        if path.exists():
            _checked(path, machine, float("inf"))
            if path.stat().st_mtime_ns > staged.stat().st_mtime_ns:
                raise Refused("A newer history is already saved here.")
            if _thread_count(path) > _thread_count(staged):
                raise Refused("The new copy has fewer conversations. Kept the previous history.")
            _continuity(path, staged)
            link = Path(tmp) / "previous"
            os.link(path, link)
            os.replace(link, folder / "previous.sqlite")
            fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        os.replace(staged, path)
        return result


def recover(folder, machine, age, *, rehearse=False, previous=False):
    path = folder / ("previous.sqlite" if previous else "statev2.sqlite")
    result = _checked(path, machine, age)
    _space(folder, path.stat().st_size)
    home = Path(tempfile.mkdtemp(prefix="drill-" if rehearse else "recovered-", dir=folder))
    keep = False
    try:
        dst = home / backup.T3_DB
        dst.parent.mkdir(parents=True, mode=0o700)
        shutil.copy2(path, dst)
        _checked(dst, machine, age)
        with dst.open("rb") as f:
            os.fsync(f.fileno())
        if rehearse:
            # Exercise SQLite's actual writer and journal in the throwaway home. Never start T3.
            with contextlib.closing(sqlite3.connect(dst.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE treehouse_restore_probe(value INTEGER)")
                db.rollback()
            _checked(dst, machine, age)
            return dict(result, rehearsed=True)
        keep = True
        return dict(result, home=str(home))
    finally:
        if not keep:
            shutil.rmtree(home)


def run(cfg, op, machine):
    import sbboxcore as core
    import sbmulti
    owner = sb.owner_account(cfg)
    if not owner or not owner.pw_uid or owner.pw_uid != os.geteuid():
        raise Refused("Only the account that owns this site's T3 can copy its history.")
    boxes = sb.boxes(cfg)
    if machine not in boxes:
        raise Refused("Name a linked machine.")
    if op == "export":
        connection = os.environ.get("SSH_CONNECTION", "").split()
        if (len(connection) != 4 or connection[0] not in boxes.values() or connection[2] != boxes[machine]
                or connection[0] == connection[2] or sys.stdout.isatty()):
            raise Refused("Only another linked machine can request this history over SSH.")
        if os.environ.get("SHAREDBOX_PRIMARY_SNAPSHOT") == "1":
            import sbfed
            if sbfed.role(cfg, me=machine) != "primary":
                raise Refused("This machine no longer has the main role.")
        return export(cfg, owner, machine, sys.stdout.buffer)
    root = _private(Path(owner.pw_dir) / ".treehouse-standby")
    folder = _private(root / machine)
    age = 2 * sb.backup_every(cfg) * 3600
    with contextlib.ExitStack() as stack:
        fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"ok": False, "busy": True, "error": "Another operation is using this standby history. Try again later."}
        if op == "fetch":
            if core.machine_name() == machine:
                raise Refused("Choose another machine to copy from.")
            dest = sbmulti.ssh_dest(machine, boxes[machine], owner.pw_name, owner.pw_dir)
            result = fetch(folder, machine, dest, age)
            os.fsync(fd)
            message = "Saved and verified the T3 history."
            # Keep the lock across both steps. A failed fetch must never rehearse a previous generation.
            if os.environ.get("SHAREDBOX_REHEARSE_AFTER_FETCH") == "1":
                try:
                    recover(folder, machine, age, rehearse=True)
                except (Refused, OSError, sqlite3.Error):
                    return {"ok": False, "drill_failed": True,
                            "error": "Saved the T3 history, but its temporary restore failed."}
                result["rehearsed"] = True
        elif op == "rehearse":
            result = recover(folder, machine, age, rehearse=True)
            message = "Restored and tested a temporary writable history, then removed it. No service was started."
        elif op in ("recover", "recover-older", "recover-previous"):
            result = recover(folder, machine, age if op == "recover" else float("inf"),
                             previous=op == "recover-previous")
            message = f"Restored the history ({result['age_s']} seconds old) in a separate home at {result['home']}. No service was started."
        else:
            result = _checked(folder / "statev2.sqlite", machine, age)
            message = "The saved T3 history passed its checks."
        return dict(result, ok=True, machine=machine, message=message)


def command(cfg, op, machine):
    try:
        if op in ("fetch", "export", "rehearse"):
            _background_io()
        return run(cfg, op, machine)
    except Refused as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        return {"ok": False, "error": "Could not verify or save this history. Check the link, disk and file permissions."}
