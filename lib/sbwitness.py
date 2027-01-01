"""The outside witness of the Successor rule (docs/successor.md): signed messages, coded machine names, and its setup.

The witness (share/witness/worker.js on Cloudflare, or lib/sharedbox-witness on any outside Linux machine) decides which
machine is the main one. It is public, so it never learns a machine's name: every machine is a code made from its roster
key (member_id), and each machine turns codes back into names with the keys it already trusts. Stdlib only."""

import hashlib
import json
import os
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

import sbcommon as sb
import sbfed

NAMESPACE = "treehouse-successor"
ETC = "/etc/sharedbox/successor"
SIGNERS = os.path.join(ETC, "witness_signers")             # the witness's own public key, as ssh-keygen -Y reads it
CF_TOKEN = "/etc/sharedbox/cloudflare-workers-token"       # only Workers Scripts: Edit; without it, the website's token
CF_NAME = "treehouse-successor-witness"
CF_DATE = "2026-01-01"
WORKER = os.path.join(sb.SHARE_DIR, "witness", "worker.js")
URL_RE = re.compile(r"https?://[A-Za-z0-9.-]{1,200}(?::\d{1,5})?(?:/[A-Za-z0-9._/-]{0,100})?")
KEY_RE = re.compile(r"ssh-ed25519 [A-Za-z0-9+/=]{40,120}")


class WitnessError(Exception):
    """Something a person can act on; the text is shown as it is."""


# ---------- coded names ----------

def member_id(pubkey):
    k = sbfed.clean_key(pubkey)
    return "m" + hashlib.sha256(f"{NAMESPACE}:{k.split()[1]}".encode()).hexdigest()[:20] if k else ""


def member_keys(me, boxes, key_path=None, signers=None):
    """{machine: its roster key} of this machine and the linked ones whose key it trusts."""
    out = {}
    try:
        with open((key_path or os.path.join(sbfed.FED_ETC, "box_ed25519")) + ".pub") as f:
            out[me] = sbfed.key_id(sbfed.clean_key(f.read()) or "")
    except (OSError, IndexError):
        pass
    try:
        with open(signers or os.path.join(sbfed.FED_ETC, "allowed_signers")) as f:
            for line in f:
                m = re.match(r"(\S+) .*?(ssh-ed25519 \S+)", line)
                if m and m[1] in boxes and m[1] != me:
                    out[m[1]] = m[2]
    except OSError:
        pass
    return {n: k for n, k in out.items() if k}


def named(doc, keys):
    """A reply with names for the codes this machine knows; an unknown code stays as it is."""
    names = {member_id(k): n for n, k in keys.items()}
    out = dict(doc)
    if out.get("main"):
        out["main"] = names.get(out["main"], out["main"])
    if isinstance(out.get("members"), list):
        out["members"] = [names.get(m, m) for m in out["members"]]
    return out


# ---------- messages ----------

def decode(outer, signers=None):
    signers = signers or SIGNERS
    if not os.path.isfile(signers):
        raise ValueError("no trusted witness key installed")
    if not isinstance(outer, dict) or not isinstance(outer.get("doc"), str) or not isinstance(outer.get("sig"), str):
        raise ValueError("missing signed witness reply")
    if not sbfed.verify(outer["doc"].encode(), outer["sig"], signers, "witness", namespace=NAMESPACE):
        raise ValueError("witness reply signature failed")
    return json.loads(outer["doc"])


def fetch(url, path, data=None, headers=None, timeout=10):
    req = urllib.request.Request(url.rstrip("/") + path, data=data, method="POST" if data is not None else "GET", headers={
        "Content-Type": "application/json", "User-Agent": "treehouse", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read(65536))


def post(url, path, sender, payload, key_path, timeout=10, signers=None, headers=None):
    boot = payload.get("boot_id")
    if boot is None:
        with open("/proc/sys/kernel/random/boot_id") as f:
            boot = f.read().strip()
    if not isinstance(boot, str) or not boot or boot == "unknown":
        raise ValueError("No boot identity for this witness request")
    binding = {"id": secrets.token_hex(32), "boot": boot, "path": path, "sender": sender}
    request = dict(payload, boot_id=boot, binding=binding)
    body = json.dumps({"sender": sender, **sbfed.wire(request, key_path, namespace=NAMESPACE)}).encode()
    reply = decode(fetch(url, path, body, headers, timeout), signers)
    if not isinstance(reply, dict) or reply.pop("binding", None) != binding:
        raise ValueError("Witness reply does not match this request and boot")
    return reply


def renew(node, send, clock, *, managed=False):
    """The main machine reports in: (when it was sent, the reply). A reply that got lost costs one more round trip: the
    witness then hands out a new token, and echoing it proves this machine hears replies."""
    for _ in range(2):
        sent = clock()
        rep = send("/renew", {"epoch": node.epoch, "boot_id": node.boot_id, "ack_token": node.last_ack_token,
                              "managed": managed})
        if rep.get("ok") or not rep.get("challenge"):
            break
        node.last_ack_token = str(rep["challenge"])
    return sent, rep


# ---------- the trusted key ----------

def write_signers(key, path=None):
    path = path or SIGNERS
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    sbfed.write_private(path, f'witness namespaces="{NAMESPACE}" {key}\n')


def trusted_key(path=None):
    try:
        with open(path or SIGNERS) as f:
            m = KEY_RE.search(f.read())
    except OSError:
        return ""
    return m[0] if m else ""


def openssh_key(raw_b64):
    """The witness's raw Ed25519 public key (or an OpenSSH line) as `ssh-ed25519 AAAA...`."""
    import base64
    s = str(raw_b64 or "").strip()
    if s.startswith("ssh-ed25519 "):
        return sbfed.key_id(sbfed.clean_key(s) or "")
    raw = base64.b64decode(s, validate=True)
    if len(raw) != 32:
        raise WitnessError("The referee's key can't be read.")
    return "ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + raw).decode()


def clean_offer(d):
    """The witness a main machine names in its signed roster, checked: {"url", "key", "watch"} or None."""
    if not isinstance(d, dict) or not URL_RE.fullmatch(str(d.get("url") or "")) or not KEY_RE.fullmatch(str(d.get("key") or "")):
        return None
    return {"url": d["url"], "key": d["key"], "watch": d.get("watch") is True}


# ---------- Cloudflare ----------

def upload_body(script, boundary, new):
    meta = {"main_module": "worker.js", "compatibility_date": CF_DATE,
            "bindings": [{"type": "durable_object_namespace", "name": "WITNESS", "class_name": "SuccessorWitness"}]}
    if new:
        meta["migrations"] = {"new_tag": "v1", "new_sqlite_classes": ["SuccessorWitness"]}
    return (f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\nContent-Type: application/json\r\n\r\n'
            f'{json.dumps(meta)}\r\n--{boundary}\r\nContent-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
            f'Content-Type: application/javascript+module\r\n\r\n{script}\r\n--{boundary}--\r\n').encode()


def cf_client(cfg):
    import sbcloudflare
    return sbcloudflare.Client(sbcloudflare.read_token(CF_TOKEN)) if os.path.exists(CF_TOKEN) else sbcloudflare.client(cfg)


def cf_install(cfg, c=None, worker=None):
    """The worker on the account that already serves the public site, with this version's code: its address."""
    acct = str(cfg.get("CF_ACCOUNT_ID") or "")
    if not acct:
        raise WitnessError("Set up the public site on Cloudflare first, or run a referee on another machine outside "
                           "the home (docs/successor.md).")
    c = c or cf_client(cfg)
    base = f"/accounts/{acct}/workers/scripts"
    new = CF_NAME not in {s.get("id") for s in c.all(base)}
    with open(worker or WORKER) as f:
        script = f.read()
    b = secrets.token_hex(24)
    req = urllib.request.Request(f"{c.base}{base}/{CF_NAME}", data=upload_body(script, b, new), method="PUT", headers={
        "Content-Type": f"multipart/form-data; boundary={b}", "Authorization": c._auth, "User-Agent": "sharedbox-admin"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            ok = json.load(r).get("success")
    except urllib.error.HTTPError as e:
        raise WitnessError(f"Cloudflare refused the referee (HTTP {e.code}). Its token needs the permission "
                           "Account, Workers Scripts, Edit.") from None
    if not ok:
        raise WitnessError("Cloudflare didn't confirm the referee. Look at the Workers page there.")
    c.call("POST", f"{base}/{CF_NAME}/subdomain", {"enabled": True, "previews_enabled": False})
    sub = (c.get(f"/accounts/{acct}/workers/subdomain") or {}).get("subdomain")
    if not sub:
        raise WitnessError("The Cloudflare account has no workers.dev address yet. Open Workers there once to get one.")
    return f"https://{CF_NAME}.{sub}.workers.dev"


def cf_secret(cfg, c, token):
    """The one-time password for registering the first machines; None takes it away again."""
    base = f"/accounts/{cfg['CF_ACCOUNT_ID']}/workers/scripts/{CF_NAME}/secrets"
    if token is None:
        c.call("DELETE", f"{base}/BOOTSTRAP_TOKEN")
    else:
        c.call("PUT", base, {"name": "BOOTSTRAP_TOKEN", "text": token, "type": "secret_text"})


# ---------- setup ----------

def patient(f, seconds, sleep=time.sleep):
    """A new address or secret takes Cloudflare a moment to serve."""
    end = time.monotonic() + seconds
    while True:
        try:
            return f()
        except (urllib.error.URLError, OSError, ValueError) as e:
            if time.monotonic() >= end:
                raise WitnessError(f"The referee doesn't answer as expected ({str(e)[:80]}).") from None
            sleep(3)


def setup(url, me, keys, boot_id, key_path, signers=None, token="", wait=90, sleep=time.sleep, wait_s=None):
    """Trust the witness at `url` and register `keys` ({machine: key}) with `me` as the main one, or, when it already has a
    record, bring its list of machines up to date. Safe to run again. Returns the names registered."""
    if not URL_RE.fullmatch(url or ""):
        raise WitnessError("That isn't an address of a referee.")
    if me not in keys:
        raise WitnessError("This machine has no roster key yet.")
    first = patient(lambda: fetch(url, "/health"), wait, sleep)
    key, known = openssh_key(first.get("pub")), trusted_key(signers)
    if known and known != key:
        raise WitnessError("The referee answers with another key than the one trusted here, so nothing was changed.")
    if not known:
        write_signers(key, signers)
    ids = {n: member_id(k) for n, k in keys.items()}
    bodies = {"members": sorted(ids.values()), "keys": {ids[n]: k for n, k in keys.items()}}

    if wait_s is not None:
        bodies["wait_s"] = wait_s

    def send(path, payload, headers=None):
        return post(url, path, ids[me], payload, key_path, signers=signers, headers=headers)
    if not decode(first, signers).get("ready"):
        rep = patient(lambda: send("/bootstrap", {"main": ids[me], "boot_id": boot_id, **bodies},
                                   {"x-bootstrap-token": token} if token else None), wait, sleep)
        if not rep.get("ok"):
            raise WitnessError(f"The referee didn't take the machines ({rep.get('error')}).")
        return sorted(keys)
    view = named(patient(lambda: send("/view", {}), 10, sleep), keys)
    if view.get("main") != me:
        raise WitnessError(f"The referee has {view.get('main')} as the main machine. Run this there.")
    rep = send("/members", {"epoch": view["epoch"], **bodies})
    if not rep.get("ok"):
        raise WitnessError(f"The referee didn't take the list of machines ({rep.get('error')}).")
    return sorted(keys)
