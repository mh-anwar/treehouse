"""Private Dream copies and project inventory. Run only as the enrolled account."""
import contextlib
import hashlib
import json
import os
import pwd
import re
import shutil
import signal
import sqlite3
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import sbcommon as sb
import sbsuccessor
import sbt3standby as copy

BLOCK = 1 << 20
DB = "userdata/statev2.sqlite"
HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
LIVE = HOME / ".dream-coding"
ROOT = HOME / ".dream-successor"
ENROLLED = "/etc/treehouse/dream-successor.json"


def git(folder, *args):
    result = subprocess.run(["git", "--no-optional-locks", "-C", folder, *args], timeout=4,
                            capture_output=True, text=True, check=True, stdin=subprocess.DEVNULL)
    return result.stdout.strip()


def projects(src):
    rows = []
    with contextlib.closing(sqlite3.connect(src.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        for key, folder in db.execute("SELECT project_id,workspace_root FROM projection_projects WHERE deleted_at IS NULL"):
            if not isinstance(folder, str) or not os.path.isabs(folder):
                continue
            item = {"id": key, "folder": folder, "local_only": None}
            item["threads"] = [r[0] for r in db.execute(
                "SELECT thread_id FROM orchestration_v2_projection_threads WHERE project_id=? AND deleted_at IS NULL", (key,))]
            rows.append(item)
            if not os.path.isdir(folder):
                continue
            try:
                url = git(folder, "remote", "get-url", "origin")
                if re.fullmatch(r"(?:https://|git@)[a-zA-Z0-9.-]+[/:][a-zA-Z0-9._/-]+", url):
                    item["remote"] = url
                item["local_only"] = bool(git(folder, "status", "--porcelain") or
                                          git(folder, "rev-list", "--max-count=1", "HEAD", "--branches",
                                              "--not", "--remotes=origin"))
            except (OSError, ValueError, subprocess.SubprocessError):
                if not os.path.exists(os.path.join(folder, ".git")):
                    item["local_only"] = True
                else:
                    with contextlib.suppress(OSError, subprocess.SubprocessError):
                        if not git(folder, "remote"):
                            item["local_only"] = True
    return rows


def status():
    record = sb.read_json(str(LIVE / "successor.json"), {})
    if record:
        record["age_s"] = max(0, int(time.time()) - record["capture"])
    try:
        rows = projects(LIVE / DB)
    except (OSError, sqlite3.Error):
        rows = []
    saved = {r["id"]: r for r in record.get("projects", [])}
    for row in rows:
        prior = saved.get(row["id"], {})
        row["missing"] = not os.path.isdir(row["folder"])
        if row["missing"]:
            row["local_only"] = prior.get("local_only")
            if prior.get("remote"):
                row.update(remote=prior["remote"], clone=True)
    returned = sb.read_json(ROOT / "returned.json", {})
    if returned and returned.get("identity") == (LIVE.stat().st_ino if LIVE.exists() else None):
        record.update(preserved=str(LIVE), possibly_newer=returned["possibly_newer"])
    record["projects"] = rows
    if "age_s" in record:
        record["notice"] = (f"Dream copy is {record['age_s']} seconds old. Later work may be missing. "
                            "Running agents did not move.")
    return record


def describe(record):
    lines = []
    if "age_s" in record:
        lines.append(record["notice"])
    if "preserved" in record:
        message = "Possible newer work in " if record.get("possibly_newer") else "Previous Dream home saved in "
        lines.append(message + record["preserved"])
    for row in record["projects"]:
        state = {True: "local work", False: "matches known remote history", None: "unknown"}[row["local_only"]]
        line = f"{row['folder']} — {state}"
        if row["missing"]:
            line += " (missing here)"
        if row.get("clone"):
            import shlex
            line += ". To restore published files, run box successor clone " + shlex.quote(row["id"])
        lines.append(line)
    return "\n".join(lines) or "No Dream projects yet."


def clone(key):
    row = next((r for r in status()["projects"] if r["id"] == key and r.get("clone")), None)
    if not row or not re.fullmatch(r"(?:https://|git@)[a-zA-Z0-9.-]+[/:][a-zA-Z0-9._/-]+", row["remote"]):
        raise ValueError("No saved Git remote for this missing project.")
    target = Path(row["folder"])
    if not target.resolve().is_relative_to(HOME) or os.path.lexists(target):
        raise ValueError("Choose a missing project inside your home.")
    subprocess.run(["git", "clone", "--", row["remote"], str(target)], check=True)
    return {"ok": True, "folder": str(target)}


class Delta:
    """Filter the existing WAL-safe page stream. Never use individual live file pages."""
    def __init__(self, out, hashes):
        self.out, self.hashes = out, hashes
        self.left = None
        self.buf = bytearray()
        self.index = 0

    def write(self, data):
        if self.left is None:
            self.left = int(data.split()[2])
            self.out.write(data)
        elif self.left:
            self.buf.extend(data)
            self.left -= len(data)
            if len(self.buf) == BLOCK or not self.left:
                if hashlib.sha256(self.buf).hexdigest() == self.hashes.get(str(self.index)):
                    self.out.write(b"=")
                else:
                    self.out.write(b"+" + self.buf)
                self.buf.clear()
                self.index += 1
        else:
            self.out.write(data)

    def flush(self):
        self.out.flush()


def send(src, name, hashes, out):
    stream = Delta(out, hashes)
    shell = copy._page_reader(src)
    if shell:
        copy._direct(shell, src, name, stream, out.fileno())
    else:
        with tempfile.TemporaryDirectory(dir=src.parent) as tmp:
            copy._stream({}, src, Path(tmp) / "snapshot", name, stream, True, True)


def receive(stream, name, old, dst):
    magic, sender, size, stamp = stream.readline(256).split()
    if magic != b"T3-2" or sender.decode() != name or not 0 < int(size) <= 64 << 30:
        raise ValueError("Unexpected Dream snapshot")
    copy._space(dst.parent, int(size))
    hashes, transferred = {}, 0
    with dst.open("xb") as out:
        for pos in range(0, int(size), BLOCK):
            length = min(BLOCK, int(size) - pos)
            tag = stream.read(1)
            if tag == b"=":
                with old.open("rb") as prev:
                    prev.seek(pos)
                    data = prev.read(length)
            elif tag == b"+":
                data = stream.read(length)
                transferred += len(data)
            else:
                raise ValueError("Interrupted Dream transfer")
            if len(data) != length:
                raise ValueError("Incomplete block")
            hashes[str(pos // BLOCK)] = hashlib.sha256(data).hexdigest()
            out.write(data)
        out.flush()
        os.fsync(out.fileno())
    digest = stream.readline(66).strip().decode()
    if digest != copy.backup.sha(str(dst)):
        raise ValueError("Dream copy checksum mismatch")
    os.utime(dst, ns=(int(stamp), int(stamp)))
    copy._verify(dst, 7200 * sb.backup_every(sb.load_config()))
    if old.exists():
        copy._continuity(old, dst)
    with contextlib.closing(sqlite3.connect(dst)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN IMMEDIATE")
        db.rollback()
    return {"hashes": hashes, "bytes": transferred, "capture": int(stamp) // 10**9, "sha": digest}


def identity(path):
    st = path.stat()
    return [st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns]


def source_state(path):
    # A WAL commit can leave the main file untouched. Also invalidate on rollback journals.
    marks = [identity(path)]
    for suffix in ("-wal", "-journal"):
        try:
            marks.append(identity(Path(str(path) + suffix)))
        except FileNotFoundError:
            marks.append(None)
    return marks


def unchanged(path, doc):
    return (path.is_file() and identity(path) == doc.get("identity")
            and not any(os.path.lexists(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")))


def transfer_timeout(*_):
    raise TimeoutError("Dream transfer took too long")


def fetch(source, epoch, folder):
    current = folder / "ready"
    old = current / DB
    previous = sb.read_json(current / "successor.json", {})
    offer = {}
    if unchanged(old, previous):
        offer = {"hashes": sb.read_json(current / "blocks.json", {}), "state": previous.get("state")}
    host = sb.boxes(sb.load_config())[source]
    cmd = ["ssh", "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=5", host,
           "python3", "-I", "/usr/lib/sharedbox/sbsuccessordream.py", "send", source, str(epoch)]
    stage = Path(tempfile.mkdtemp(dir=folder))
    try:
        (stage / "userdata").mkdir()
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.PIPE) as peer:
            try:
                peer.stdin.write(json.dumps(offer).encode() + b"\n")
                peer.stdin.close()
                header = json.loads(peer.stdout.readline(4 << 20))
                if header["same"]:
                    if not offer.get("state") or not unchanged(old, previous):
                        raise ValueError("No matching local history")
                    result = dict(previous, capture=header["capture"], bytes=0)
                else:
                    result = receive(peer.stdout, source, old, stage / DB)
                    result["state"] = json.loads(peer.stdout.readline(1024))
                if peer.stdout.read(1) or peer.wait(timeout=5):
                    raise ValueError("Dream sender did not finish")
            finally:
                if peer.poll() is None:
                    peer.kill()
        result.update(source=source, epoch=epoch, projects=header["projects"])
        if header["same"]:
            sb.write_json_durable(current / "successor.json", result, mode=0o600)
            return result["capture"]
        sb.write_json_durable(stage / "blocks.json", result.pop("hashes"), mode=0o600)
        result["identity"] = identity(stage / DB)
        sb.write_json_durable(stage / "successor.json", result, mode=0o600)
        copy._sync_folder(stage / "userdata")
        prior = folder / "prior"
        if prior.exists():
            shutil.rmtree(prior)
        if current.exists():
            current.rename(prior)
        stage.rename(current)
        copy._sync_folder(folder)
        return result["capture"]
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def install(folder, source, epoch, *, check=False):
    ready = folder / "ready"
    saved = sb.read_json(str(LIVE / "successor.json"), {})
    if saved.get("epoch") == epoch and saved.get("source") == source:
        if not (LIVE / DB).is_file():
            raise ValueError("Installed Dream history is missing")
        return saved["capture"]
    doc = sb.read_json(str(ready / "successor.json"), {})
    if (doc.get("source") != source or doc.get("epoch") != epoch or
            not 0 <= time.time() - doc["capture"] <= 7200 * sb.backup_every(sb.load_config())):
        raise ValueError("No fresh Dream copy")
    if not unchanged(ready / DB, doc):
        raise ValueError("Changed Dream copy")
    if check:
        return doc["capture"]
    archive = HOME / f".dream-return-{epoch}"
    if LIVE.exists():
        if archive.exists():
            raise ValueError("Already have a saved home")
        LIVE.rename(archive)
    if archive.exists():
        doc["preserved"] = str(archive)
        returned = sb.read_json(ROOT / "returned.json", {})
        doc["possibly_newer"] = (returned.get("identity") != archive.stat().st_ino
                                 or returned.get("possibly_newer", True))
        sb.write_json_durable(ready / "successor.json", doc, mode=0o600)
    ready.rename(LIVE)
    copy._sync_folder(HOME)
    return doc["capture"]


def main():
    os.umask(0o077)
    op, source, generation = sys.argv[1:]
    me = pwd.getpwuid(os.getuid()).pw_name
    epoch = int(generation)
    if not os.getuid() or me not in sb.read_json(ENROLLED, []) or source not in sb.boxes(sb.load_config()):
        raise ValueError("Not a Dream member")
    copy._background_io()
    if op == "send":
        offer = json.loads(sys.stdin.buffer.readline(8 << 20))
        permit = sb.read_json(sbsuccessor.LEASE_RUN, {})
        cfg = sb.load_config()
        watch = cfg.get("SUCCESSOR_MODE") == "watch" and cfg.get("BOX_ROLE") == "primary"
        active = (cfg.get("SUCCESSOR_MODE") == "active" and
                  sbsuccessor.lease_valid(permit, "role", time.clock_gettime(time.CLOCK_BOOTTIME))
                  and permit["main"] == source and permit["epoch"] == epoch)
        if socket.gethostname().split(".")[0] != source or not (watch or active):
            raise ValueError("Not the current main")
        src = LIVE / DB
        if src.resolve() != src or src.stat().st_uid != os.getuid():
            raise ValueError("Expected a Dream database owned by this account")
        inventory = projects(src)
        stamp = int(time.time())
        before = source_state(src)
        same = before == offer.get("state")
        print(json.dumps(dict(projects=inventory, same=same, capture=stamp)), flush=True)
        if not same:
            send(src, source, offer.get("hashes", {}), sys.stdout.buffer)
            # Only cache an identity when it held for the entire logical read.
            print(json.dumps(before if before == source_state(src) else None), flush=True)
        return
    copy._private(ROOT)
    if op == "returned":
        # The witness reports the oldest successful capture. A later mtime is a warning, never a merge rule.
        later = any(p.is_file() and p.stat().st_mtime > epoch for p in (LIVE / DB, LIVE / (DB + "-wal")))
        sb.write_json_durable(ROOT / "returned.json", {"identity": LIVE.stat().st_ino,
                              "possibly_newer": later}, mode=0o600)
        print(1)
        return
    folder = copy._private(ROOT / f"{source}-{epoch}")
    with sb.file_lock(str(folder / "lock"), wait=0):
        if not (folder / "ready").exists() and (folder / "prior").exists():
            (folder / "prior").rename(folder / "ready")
        if op == "fetch":
            # Unwind the staging directory and close SSH before the scheduler's hard deadline.
            signal.signal(signal.SIGALRM, transfer_timeout)
            signal.alarm(170)
            print(fetch(source, epoch, folder))
        elif op in ("install", "check"):
            print(install(folder, source, epoch, check=op == "check"))


if __name__ == "__main__":
    main()
