"""Owner-only, one-shot T3 history transfer. This never touches a standby's live T3 home."""

import binascii
import contextlib
import ctypes
import fcntl
import hashlib
import io
import os
from pathlib import Path
import select
import shutil
import signal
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
TRANSFER_SECONDS = 1800
WAL_GROWTH_LIMIT = 256 << 20
MIN_LIVE_FREE = 1 << 30
BUSY = 75
DRILL_FAILED = 65
TRANSFER_TIMEOUT = 124


class Refused(Exception):
    pass


class TransferTimeout(Refused):
    pass


def _private(path):
    path.mkdir(mode=0o700, exist_ok=True)
    st = path.lstat()
    if (path.resolve() != path or not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077
            or st.st_uid != os.geteuid()):
        raise Refused("The folder for saved histories must be private and belong to this account.")
    return path


def _marker(folder):
    st = folder.lstat()
    return backup.CACHE_TAG + f"\n# Treehouse standby scratch v1 {folder.name} {st.st_ino}\n".encode()


def _scratch(folder):
    # Restic and the backup size estimator already honor this marker.
    # Only mark newly created scratch directories, never saved histories.
    (Path(folder) / "CACHEDIR.TAG").write_bytes(_marker(Path(folder)))


def _clear_partials(root, *, sending=False):
    # Only under the matching export or per-primary lock. SIGKILL skips
    # TemporaryDirectory cleanup. Never infer ownership from a prefix alone.
    kinds = (".t3-send-",) if sending else (".incoming-", "drill-")
    for kind in kinds:
        for work in root.glob(kind + "*"):
            try:
                st = work.lstat()
                if st.st_uid != os.geteuid() or st.st_mode != (stat.S_IFDIR | 0o700) or work.resolve() != work:
                    continue
                tag = work / "CACHEDIR.TAG"
                mark = _marker(work)
                meta = tag.lstat()
                if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_uid != st.st_uid
                        or meta.st_size != len(mark) or tag.read_bytes() != mark):
                    continue
                # Check the entire layout before unlinking any file. Never
                # follow a directory symlink or delete unknown contents.
                db = work / (backup.T3_DB if kind == "drill-" else "statev2.sqlite")
                names = {db, tag}
                if sending:
                    names.update(work / (db.name + suffix) for suffix in (".tmp", ".tmp-journal"))
                if kind == "drill-":
                    names.update(db.with_name(db.name + suffix) for suffix in ("-journal", "-shm", "-wal"))
                directories = [] if db.parent == work else [db.parent, db.parent.parent]
                for directory in [work, *reversed(directories)]:
                    info = directory.lstat()
                    if not stat.S_ISDIR(info.st_mode) or info.st_uid != st.st_uid or info.st_dev != st.st_dev:
                        raise ValueError
                    for item in directory.iterdir():
                        if item in directories:
                            continue
                        info = item.lstat()
                        if (item == work / "previous" and kind == ".incoming-" and stat.S_ISREG(info.st_mode)
                                and info.st_uid == st.st_uid and info.st_nlink > 1
                                and os.path.samestat(info, (root / db.name).lstat())):
                            names.add(item)
                            continue
                        if (item not in names or not stat.S_ISREG(info.st_mode) or info.st_uid != st.st_uid
                                or info.st_nlink != 1 or info.st_dev != st.st_dev):
                            raise ValueError
                for item in names - {tag}:
                    item.unlink(missing_ok=True)
                for directory in directories:
                    directory.rmdir()
                tag.unlink()
                work.rmdir()
            except (OSError, ValueError):
                continue  # An ambiguous or older workspace stays untouched.


def _verify(path, age, *, defer_integrity=False):
    check = snapshot.inspect_copy(str(path), time.time(), age, defer_integrity=defer_integrity)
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


def export(cfg, owner, machine, out):
    """Stream a self-contained database, including committed changes still in the live WAL."""
    slot = backup.site_copy(cfg, owner)
    if str(cfg.get("OWNER_SITE_T3") or "").strip() and not sb.owner_site_t3(cfg)[1]:
        raise Refused("The main machine's T3 home is not configured correctly.")
    src = Path(slot[1] if slot else owner.pw_dir) / backup.T3_DB
    if src.resolve() != src or not src.is_file() or src.stat().st_uid != owner.pw_uid:
        raise Refused("There is no owner T3 history to copy.")
    # A second fetch must not reserve another database's worth of space
    # while this one is being staged or streamed to a different standby.
    root = _private(Path(owner.pw_dir) / ".treehouse-standby")
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(sb.file_lock(str(root / ".export.lock"), wait=0))
        except TimeoutError:
            raise Refused("Another standby is already copying this history.") from None
        _clear_partials(Path(owner.pw_dir), sending=True)
        try:
            fd = out.fileno()
        except io.UnsupportedOperation:  # in-memory transfer
            fd = None
        streamed = os.environ.get("SHAREDBOX_T3_STREAM_CHECKSUM") == "1"
        defer = streamed and os.environ.get("SHAREDBOX_T3_VERIFY_ON_RECEIPT") == "1"
        if defer and (shell := _page_reader(src)):
            return _direct(shell, src, machine, out, fd)
        tmp = stack.enter_context(tempfile.TemporaryDirectory(dir=owner.pw_dir, prefix=".t3-send-"))
        _scratch(tmp)
        path = Path(tmp) / src.name
        _send_to_peer(fd, lambda: _stream(cfg, src, path, machine, out, streamed, defer))


def _page_reader(src):
    # The NixOS shell has sqlite_dbpage even when Python's SQLite does
    # not. Probe the shell without opening the live database. A rollback
    # journal would block writers for the entire network transfer.
    with src.open("rb") as f:
        if f.read(20)[18:] != b"\x02\x02":
            return None
    shell = ["sqlite3", "-batch", "-bail", "-safe", "-readonly", "-init", os.devnull,
             "-noheader", "-list"]
    try:
        probe = subprocess.run([*shell, ":memory:", "SELECT pgno,hex(data) FROM sqlite_dbpage('main') LIMIT 0"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=3)
        if not probe.returncode:
            return shell
    except (OSError, subprocess.TimeoutExpired):
        pass


def _follow_supervisor():
    # This single-threaded Linux command forks both the SQLite reader
    # and the sender. Neither can rely on the other noticing a broken
    # pipe while blocked. Arm each before it does any work.
    parent = os.getpid()
    prctl = ctypes.CDLL(None).prctl

    def arm():
        # PR_SET_PDEATHSIG. Recheck in case the supervisor died before prctl.
        if prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != parent:
            os._exit(1)
    return arm


def _direct(shell, src, machine, out, fd):
    # Ask SQLite for logical pages, never raw WAL bytes. Keep one read
    # transaction so concurrent commits cannot change the page sequence.
    sql = f"""
        PRAGMA trusted_schema=OFF;
        PRAGMA query_only=ON;
        BEGIN;
        SELECT EXISTS(SELECT 1 FROM sqlite_schema);
        PRAGMA main.journal_mode;
        PRAGMA main.page_size;
        PRAGMA main.page_count;
        SELECT EXISTS({snapshot.HAS_CONVERSATION});
        SELECT pgno,hex(data) FROM sqlite_dbpage('main') ORDER BY pgno;
        COMMIT;
        SELECT 'done';
    """
    original = src.stat()
    wal = src.with_name(src.name + "-wal")

    def log_size():
        try:
            return wal.stat().st_size
        except FileNotFoundError:
            return 0

    # A slow receiver can prevent WAL recycling. Monitor the source
    # filesystem even when the writer is blocked in an SSH pipe.
    limit = log_size() + WAL_GROWTH_LIMIT

    def check():
        if not os.path.samestat(original, src.lstat()):
            raise Refused("The source history was replaced during transfer.")
        if log_size() > limit or backup.free_total(str(src.parent))[0] < MIN_LIVE_FREE:
            raise Refused("Stopped the transfer to leave space for live conversations.")

    check()
    stamp = time.time_ns()
    # Own both children here. On cancellation the supervisor can reap
    # the reader and release its WAL snapshot even if the sender is stuck.
    with subprocess.Popen([*shell, str(src), sql], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, preexec_fn=_follow_supervisor()) as reader:
        try:
            _send_to_peer(fd, lambda: _pages(reader.stdout, machine, stamp, out), check)
            if reader.wait(timeout=5):
                raise Refused("SQLite could not finish reading this history.")
            check()
        finally:
            if reader.poll() is None:
                reader.kill()


def _pages(stream, machine, stamp, out):
    def number():
        line = stream.readline(24)
        if not line.endswith(b"\n") or not line[:-1].isdigit():
            raise Refused("Could not read the SQLite snapshot.")
        return int(line)

    number()  # schema read pinned the snapshot
    if stream.readline(16) != b"wal\n":
        raise Refused("The history journal changed during transfer.")
    size, count = number(), number()
    if not 512 <= size <= 65536 or size & (size - 1) or not 0 < count < 2**32:
        raise Refused("Invalid SQLite snapshot dimensions.")
    if number() != 1:
        raise Refused(snapshot.REASONS["empty"])
    out.write(f"T3-2 {machine} {size * count} {stamp}\n".encode())
    digest = hashlib.sha256()
    yield_io = backup._yield_on_stalls()
    for pgno in range(1, count + 1):
        index, _, data = stream.readline(2 * size + 16).partition(b"|")
        if index != str(pgno).encode() or len(data) != 2 * size + 1 or not data.endswith(b"\n"):
            raise Refused("A page is missing from the SQLite snapshot.")
        try:
            block = binascii.unhexlify(data[:-1])
        except binascii.Error:
            raise Refused("SQLite sent an unreadable page.") from None
        digest.update(block)
        out.write(block)
        if pgno * size % (4 << 20) == 0:
            yield_io()
    if stream.readline(6) != b"done\n" or stream.read(1):
        raise Refused("SQLite did not finish the snapshot.")
    out.write(digest.hexdigest().encode() + b"\n")
    out.flush()


def _send_to_peer(fd, send, check=None):
    if fd is None:
        return send()
    # SSH stdin is already closed on a healthy transfer. Watch the output
    # pipe even while SQLite is inside a long backup or integrity check.
    poll = select.poll()
    poll.register(fd, 0)  # only error, hangup and invalid descriptor events
    if poll.poll(0):
        raise Refused("The standby connection closed before the transfer.")
    arm = _follow_supervisor()
    pid = os.fork()
    if not pid:
        arm()
        code = 1
        try:
            send()
            code = 0
        except Refused as exc:
            print(exc, file=sys.stderr, flush=True)
        finally:
            os._exit(code)
    # Reap the sender before closing the page reader or removing any
    # staged files, including on timeout or a broken pipe.
    try:
        with os.fdopen(os.pidfd_open(pid), "rb", buffering=0) as child:
            poll.register(child, select.POLLIN)
            deadline = time.monotonic() + TRANSFER_SECONDS
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise Refused("The standby connection timed out.")
                events = dict(poll.poll(max(1, int(1000 * (min(1, left) if check else left)))))
                if child.fileno() in events:
                    break
                if events:
                    raise Refused("The standby connection closed.")
                if check:
                    check()
    except BaseException:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)
        raise
    finally:
        _, status = os.waitpid(pid, 0)
    if status:
        raise Refused("Could not finish sending the T3 history.")


def _stream(cfg, src, path, machine, out, streamed, defer):
    if backup.copy_db(str(src), str(path)):
        raise Refused("Could not save the T3 history for transfer.")
    _verify(path, 2 * sb.backup_every(cfg) * 3600, defer_integrity=defer)
    st = path.stat()
    # New standbys request the checksum after the payload. Older
    # standbys expect the original header and still need a separate read.
    if streamed:
        out.write(f"T3-2 {machine} {st.st_size} {st.st_mtime_ns}\n".encode())
        digest = hashlib.sha256()
        with path.open("rb") as source:
            while block := source.read(CHUNK):
                digest.update(block)
                out.write(block)
            end = os.fstat(source.fileno())
            if (not os.path.samestat(st, end) or st.st_size != end.st_size
                    or st.st_ctime_ns != end.st_ctime_ns):
                raise Refused("The history changed while it was being sent.")
        out.write(digest.hexdigest().encode() + b"\n")
    else:
        checksum = backup.sha(str(path))
        out.write(f"T3-1 {machine} {st.st_size} {st.st_mtime_ns} {checksum}\n".encode())
        with path.open("rb") as source:
            shutil.copyfileobj(source, out, CHUNK)
    out.flush()


def _receive(stream, machine, file):
    fields = stream.readline(256).split()
    trailer = len(fields) == 4 and fields[0] == b"T3-2"
    header = len(fields) == 5 and fields[0] == b"T3-1"
    if not (trailer or header) or fields[1] != machine.encode() or not all(v.isdigit() for v in fields[2:4]):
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
    expected = digest.hexdigest().encode()
    matches = stream.readline(66) == expected + b"\n" if trailer else fields[4] == expected
    if not matches or stream.read(1):
        raise Refused("The received history did not match what the other machine sent.")
    file.flush()
    os.utime(file.name, ns=(stamp, stamp))
    # Store identity, time and checksum on the same inode so publication needs one rename.
    label = b" ".join((machine.encode(), fields[3], expected))
    os.setxattr(file.name, LABEL, label)
    os.fsync(file.fileno())
    return label


def _checked(path, machine, age, *, receipt=None, already_verified=False):
    # A newly copied file with the same verified content needs no second
    # structural scan before the drill. Always rehash the bytes on disk.
    result = _verify(path, age, defer_integrity=receipt is not None and already_verified)
    expected = f"{machine} {path.stat().st_mtime_ns} {backup.sha(str(path))}".encode()
    if (os.getxattr(path, LABEL) != expected
            or (receipt is not None and receipt != expected)):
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


def _sync_folder(folder):
    fd = os.open(folder, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _transfer(proc, machine, file):
    try:
        label = _receive(proc.stdout, machine, file)
    except Refused:
        # EOF can arrive just before timeout reports its exit code. Don't
        # wait indefinitely on an invalid header or body.
        with contextlib.suppress(subprocess.TimeoutExpired):
            if proc.wait(timeout=1) == TRANSFER_TIMEOUT:
                raise TransferTimeout("The history transfer exceeded 30 minutes.") from None
        raise
    code = proc.wait()
    if code == TRANSFER_TIMEOUT:
        raise TransferTimeout("The history transfer exceeded 30 minutes.")
    if code:
        raise Refused("The other machine did not finish sending its history.")
    return label


def fetch(folder, machine, dest, age, *, rehearse=False):
    remote = "SHAREDBOX_T3_VERIFY_ON_RECEIPT=1 SHAREDBOX_T3_STREAM_CHECKSUM=1 box copies export " + machine
    if os.environ.get("SHAREDBOX_PRIMARY_SNAPSHOT") == "1":
        remote = "SHAREDBOX_PRIMARY_SNAPSHOT=1 " + remote
    cmd = ["timeout", "--kill-after=10", str(TRANSFER_SECONDS), "ssh", "-T", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
           "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
           "--", dest, remote]
    path = folder / "statev2.sqlite"
    _clear_partials(folder)
    with tempfile.TemporaryDirectory(dir=folder, prefix=".incoming-") as tmp:
        _scratch(tmp)
        staged = Path(tmp) / path.name
        with staged.open("xb") as file, subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                                           stderr=subprocess.DEVNULL) as proc:
            os.fchmod(file.fileno(), 0o600)
            try:
                label = _transfer(proc, machine, file)
            finally:
                if proc.poll() is None:
                    proc.terminate()
        result = _checked(staged, machine, age, receipt=label)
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
            _sync_folder(folder)
        os.replace(staged, path)
    _sync_folder(folder)
    # Keep the same lock and the original, in-memory receipt across both
    # steps. A failed fetch cannot rehearse an earlier generation.
    if rehearse:
        try:
            recover(folder, machine, age, rehearse=True, receipt=label)
        except (Refused, OSError, sqlite3.Error):
            return {"ok": False, "drill_failed": True,
                    "error": "Saved the T3 history, but its temporary restore failed."}
        result["rehearsed"] = True
    return result


def recover(folder, machine, age, *, rehearse=False, previous=False, receipt=None, probe=False):
    path = folder / ("previous.sqlite" if previous else "statev2.sqlite")
    if receipt is None:
        _clear_partials(folder)
        result = _checked(path, machine, age)
    else:
        # The scheduled drill just verified this generation under the
        # directory lock. Bind the copy to that receipt, never a disk cache.
        result = _verify(path, age, defer_integrity=True)
        if not rehearse or previous or os.getxattr(path, LABEL) != receipt:
            raise Refused("The saved history changed before its restore test.")
    _space(folder, path.stat().st_size)
    home = Path(tempfile.mkdtemp(prefix="drill-" if rehearse else "recovered-", dir=folder))
    keep = False
    try:
        if rehearse:
            _scratch(home)
        dst = home / backup.T3_DB
        dst.parent.mkdir(parents=True, mode=0o700)
        shutil.copy2(path, dst)
        _checked(dst, machine, age, receipt=receipt, already_verified=True)
        with dst.open("rb") as f:
            os.fsync(f.fileno())
        if rehearse or probe:
            # A promotion tests the exact generation it keeps, under the same directory lock.
            with contextlib.closing(sqlite3.connect(dst.as_uri() + "?mode=rw", uri=True, timeout=2)) as db:
                db.execute("PRAGMA trusted_schema=OFF")
                db.execute("BEGIN IMMEDIATE")
                db.execute("CREATE TABLE treehouse_restore_probe(value INTEGER)")
                db.rollback()
            result = _checked(dst, machine, age, receipt=receipt)
            if rehearse:
                return dict(result, rehearsed=True)
            result["capture"] = int(dst.stat().st_mtime)
            for parent in (dst.parent, dst.parent.parent, home, folder):
                _sync_folder(parent)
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
            # The site account cannot read the private authority record. The root-published
            # permit is sufficient for this read-only export, never for starting a writer.
            if cfg.get("SUCCESSOR_MODE") == "active":
                import sbsuccessor
                permit = sb.read_json(sbsuccessor.LEASE_RUN, {})
                current = (sbsuccessor.lease_valid(permit, "role", time.clock_gettime(time.CLOCK_BOOTTIME))
                           and permit.get("main") == machine)
            else:
                current = sbfed.role(cfg, me=machine) == "primary"
            if not current:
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
            result = fetch(folder, machine, dest, age,
                           rehearse=os.environ.get("SHAREDBOX_REHEARSE_AFTER_FETCH") == "1")
            if result.get("drill_failed"):
                return result
            message = "Saved and verified the T3 history."
        elif op == "rehearse":
            result = recover(folder, machine, age, rehearse=True)
            message = "Restored and tested a temporary writable history, then removed it. No service was started."
        elif op in ("recover", "recover-older", "recover-previous"):
            result = recover(folder, machine, age if op == "recover" else float("inf"),
                             previous=op == "recover-previous",
                             probe=op == "recover" and os.environ.get("SHAREDBOX_PRIMARY_SNAPSHOT") == "1")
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
    except TransferTimeout as exc:
        return {"ok": False, "transfer_timeout": True, "error": str(exc)}
    except Refused as exc:
        return {"ok": False, "error": str(exc)}
    except (OSError, sqlite3.Error, subprocess.SubprocessError):
        return {"ok": False, "error": "Could not verify or save this history. Check the link, disk and file permissions."}
