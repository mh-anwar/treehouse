"""Member-side transfer for a single registered application. Only the app interprets payloads."""
import hashlib
import json
import os
import pwd
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import sbcommon as sb
import sbsuccessor
from sbt3standby import _background_io, _private, _space, _sync_folder

BLOCK = 1 << 20
FRESH = 30 * 60
INTERVAL = 12 * 60
KEYS = Path("/run/sharedbox/successor-app/keys")
MANIFEST = "/etc/treehouse/successor-app.json"


def manifest():
    try:
        with open(MANIFEST) as f:
            doc = json.load(f)
    except FileNotFoundError:
        return {}
    if doc["version"] != 1 or not doc["members"] or not sb.BOX_NAME_RE.fullmatch(doc["id"]):
        raise ValueError("Invalid application manifest")
    return doc


def invoke(action, **params):
    cmd = manifest()["commands"].get(action)
    if not cmd:
        raise ValueError("This application does not support that operation")
    if not os.getuid() or not os.path.isabs(cmd[0]):
        raise ValueError("Application commands require a member account and an absolute executable")
    result = subprocess.run(cmd, input=json.dumps(params).encode(), stdout=subprocess.PIPE,
                            check=True, timeout=90 if action == "restore" else 160)
    answer = json.loads(result.stdout)
    if not isinstance(answer, dict) or answer.get("ok") is not True:
        raise ValueError("Application did not confirm " + action)
    return answer


def identity(path):
    st = path.stat()
    return [st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns]


def unchanged(folder, doc):
    return all((folder / k).is_file() and identity(folder / k) == doc.get(k) for k in ("payload", "extra"))


def exact(stream, size):
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Incomplete snapshot")
    return data


def send(out, offer):
    app = manifest()
    if offer["app"] != app["id"]:
        raise ValueError("Different applications on the two machines")
    stamp = int(time.time())
    with subprocess.Popen(app["commands"]["copy"], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            proc.stdin.write(json.dumps({"state": offer.get("state")}).encode())
            proc.stdin.close()
            header = json.loads(proc.stdout.readline(4 << 20))
            header.update(capture=stamp, busy=sb.read_psi("io", include_recent=True).get("full", 0) >= 25)
            out.write(json.dumps(header).encode() + b"\n")
            if not header.get("same"):
                digest = hashlib.sha256()
                extra = exact(proc.stdout, header.get("extra", 0))
                out.write(extra)
                digest.update(extra)
                for pos in range(0, header["size"], BLOCK):
                    data = exact(proc.stdout, min(BLOCK, header["size"] - pos))
                    digest.update(data)
                    match = offer.get("hashes", {}).get(str(pos // BLOCK)) == hashlib.sha256(data).hexdigest()
                    out.write(b"=" if match else b"+" + data)
                out.write(digest.digest())
            if proc.stdout.read(1) or proc.wait():
                raise ValueError("Application snapshot failed")
            out.flush()
        finally:
            if proc.poll() is None:
                proc.kill()


def receive(stream, header, current, stage):
    size = header["size"]
    if not 0 < size <= 64 << 30 or not 0 <= header.get("extra", 0) <= 1 << 20:
        raise ValueError("Unexpected snapshot size")
    dst = stage / "payload"
    _space(stage, max(0, size - (dst.stat().st_size if dst.exists() else 0)))
    extra = exact(stream, header.get("extra", 0))
    with (stage / "extra").open("wb") as f:
        f.write(extra)
        f.flush()
        os.fsync(f.fileno())
    hashes = {}
    with dst.open("r+b" if dst.exists() else "xb+") as out:
        for pos in range(0, size, BLOCK):
            length = min(BLOCK, size - pos)
            tag = exact(stream, 1)
            if tag == b"=":
                with (current / "payload").open("rb") as prev:
                    prev.seek(pos)
                    data = exact(prev, length)
            elif tag == b"+":
                data = exact(stream, length)
            else:
                raise ValueError("Unknown block")
            hashes[str(pos // BLOCK)] = hashlib.sha256(data).hexdigest()
            # The inactive file may be two revisions behind or contain a torn update.
            out.seek(pos)
            if out.read(length) != data:
                out.seek(pos)
                out.write(data)
        out.truncate(size)
        out.flush()
        os.fsync(out.fileno())
    digest = hashlib.sha256((stage / "extra").read_bytes())
    with dst.open("rb") as f:
        while block := f.read(BLOCK):
            digest.update(block)
    if exact(stream, 32) != digest.digest():
        raise ValueError("Snapshot checksum mismatch")
    return hashes


def fetch(source, epoch, folder, key):
    current, prior, stage = (folder / slot for slot in ("ready", "prior", "work"))
    previous = sb.read_json(current / "receipt.json", {})
    offer = {"app": manifest()["id"]}
    if unchanged(current, previous):
        offer.update(hashes=sb.read_json(current / "blocks.json", {}), state=previous.get("state"))
    host = sb.boxes(sb.load_config())[source]
    cmd = ["ssh", "-T", "-F", "/dev/null", "-i", str(key), "-oIdentitiesOnly=yes",
           "-oIdentityAgent=none", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
           "-oUserKnownHostsFile=" + str(KEYS / "hosts"), "-oConnectTimeout=5", host,
           "send", source, str(epoch)]
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stdin=subprocess.PIPE) as peer:
        try:
            peer.stdin.write(json.dumps(offer).encode() + b"\n")
            peer.stdin.close()
            header = json.loads(peer.stdout.readline(4 << 20))
            if header.get("same"):
                if not offer.get("state") or not unchanged(current, previous):
                    raise ValueError("No matching verified snapshot")
            else:
                if prior.exists():
                    prior.rename(stage)
                _private(stage)
                hashes = receive(peer.stdout, header, current, stage)
            if peer.stdout.read(1) or peer.wait(timeout=5):
                raise ValueError("Sender did not finish")
        finally:
            if peer.poll() is None:
                peer.kill()
    stamp = header["capture"]
    if not 0 <= time.time() - stamp <= FRESH:
        raise ValueError("Unexpected capture time")
    target = current if header.get("same") else stage
    if target == stage:
        invoke("check", directory=str(stage), previous=str(current) if current.exists() else None)
        sb.write_json_durable(stage / "blocks.json", hashes, mode=0o600)
    receipt = dict(source=source, epoch=epoch, capture=stamp, state=header.get("state"),
                   metadata=header.get("metadata"), payload=identity(target / "payload"), extra=identity(target / "extra"))
    sb.write_json_durable(target / "receipt.json", receipt, mode=0o600)
    if target == stage:
        if current.exists():
            current.rename(prior)
            _sync_folder(folder)
        stage.rename(current)
        _sync_folder(folder)
    return stamp, receipt["payload"][1], int(header["busy"])


def timeout(*_):
    raise TimeoutError("Snapshot deadline")


def main():
    os.umask(0o077)
    args = sys.argv[1:]
    if args == ["forced"]:
        args = os.environ.get("SSH_ORIGINAL_COMMAND", "").split()
        if len(args) != 3 or args[0] != "send":
            raise ValueError("Only the sender is allowed")
    op, source, generation = args
    user = pwd.getpwuid(os.getuid())
    epoch = int(generation)
    app, cfg = manifest(), sb.load_config()
    if not user.pw_uid or user.pw_name not in app["members"] or source not in sb.boxes(cfg):
        raise ValueError("Not enrolled")
    root = _private(_private(Path(user.pw_dir) / ".treehouse-successor") / app["id"])
    key = root / "sender"
    if op == "key":
        if not key.exists():
            subprocess.run(["ssh-keygen", "-q", "-N", "", "-t", "ed25519", "-f", key], check=True)
        print(Path(str(key) + ".pub").read_text().strip())
        return
    _background_io()
    if op == "send":
        permit = sb.read_json(sbsuccessor.LEASE_RUN, {})
        watch = cfg.get("SUCCESSOR_MODE") == "watch" and cfg.get("BOX_ROLE") == "primary"
        active = (cfg.get("SUCCESSOR_MODE") == "active" and
                  sbsuccessor.lease_valid(permit, "role", time.clock_gettime(time.CLOCK_BOOTTIME))
                  and permit["main"] == source and permit["epoch"] == epoch)
        if socket.gethostname().split(".")[0] != source or not (watch or active):
            raise ValueError("Not the current main")
        send(sys.stdout.buffer, json.loads(sys.stdin.buffer.readline(8 << 20)))
        return
    if op == "returned":
        invoke("returned", source=source, capture=epoch)
        print(1)
        return
    folder = _private(root / f"{source}-{epoch}")
    with sb.file_lock(str(folder / "lock"), wait=0):
        ready, prior = folder / "ready", folder / "prior"
        installing = folder / "installing.json"
        if op == "install" and installing.exists():
            request = sb.read_json(installing)
            invoke("install", **request)
            print(request["capture"])
            return
        if not ready.exists() and prior.exists():
            prior.rename(ready)
        if op == "fetch":
            signal.signal(signal.SIGALRM, timeout)
            signal.alarm(170)
            print(*fetch(source, epoch, folder, key))
            return
        doc = sb.read_json(ready / "receipt.json", {})
        if (doc.get("source"), doc.get("epoch")) != (source, epoch) or not unchanged(ready, doc):
            raise ValueError("No matching verified application copy")
        if op == "install":
            request = dict(directory=str(ready), source=source, epoch=epoch, capture=doc["capture"],
                           metadata=doc["metadata"], freshSeconds=FRESH)
            sb.write_json_durable(installing, request, mode=0o600)
            invoke("install", **request)
        print(doc["capture"])


if __name__ == "__main__":
    main()
