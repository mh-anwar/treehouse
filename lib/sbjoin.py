"""A new machine joins the linked ones by itself: the code, the proof both sides give, and the machine list.

docs/joining.md has the flow and the threat model. In short:

  1. The main machine makes a code for one planned machine name. It keeps only a verifier (below), never the code.
  2. The new machine, on Tailscale, sends its own signing key and SSH host key with a proof that it has the code. The
     proof covers every field, so nothing in the request can be changed or sent again from another address.
  3. The main machine records the keys, and answers with every machine's address and key, proving that it is the
     machine that made the code. The new machine believes nothing else.
  4. The main machine's signed roster (lib/sbfed.py) carries the machine list; the others take new and removed machines
     from it, only from the machine they already follow as the main one.

The proof is SCRAM's (RFC 5802) with scrypt in place of PBKDF2: from the code come a client key and a server key. The
main machine stores the *hash* of the client key and the server key, so reading its file doesn't let anyone join. A
request's proof is the client key hidden by a keystream only the holder of that hash can make. A machine that only
pretends to be the main one learns nothing it can use: the code has 95 random bits.

Pure logic, stdlib only (ssh-keygen through sbfed). The root side is lib/sbadminjoin.py; the installer uses this file
too, on a system without treehouse.
"""

import hashlib
import hmac
import ipaddress
import json
import re
import secrets
import tempfile
import urllib.error
import urllib.request

import sbfed

NAMESPACE = "treehouse-join"
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,30}")
PRINT_RE = re.compile(r"[0-9a-f]{16}")
TAILNET = ipaddress.ip_network("100.64.0.0/10")
ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"       # Crockford's base 32: no I, L, O or U to misread
CODE_LEN = 25                # 5 for the main machine's address, 19 random (95 bits), 1 to catch a typing mistake
HOURS, MAX_HOURS = 4, 72     # how long a code works, unless asked otherwise, and at most
CHECK_KEEPS_S = 3 * 3600     # a computer that proved the code before installing gets at least this long
CHECK_MAX_S = 24 * 3600      # ... but never past this age of the code
GIVE_UP_S = MAX_HOURS * 3600 # the new machine stops trying and forgets the code after this
MAX_BODY = 16 << 10
MAX_ANSWER = 64 << 10
MAX_MACHINES = 32
MAX_REMOVED = 64
OFF_S = sbfed.OFFLINE_S      # a machine whose newest roster is older than this is taken to be off
GRACE_S = 900                # linking takes a few minutes; what is missing after this is said as missing


# ---------- the code ----------

def _b32(n, size):
    return "".join(ALPHABET[(n >> (5 * i)) & 31] for i in reversed(range(size)))


def _check(body):
    return ALPHABET[hashlib.sha256(("treehouse-join-code:" + body).encode()).digest()[0] & 31]


def new_code(ip):
    """A code for the main machine at this Tailscale address."""
    n = int(ipaddress.ip_address(ip)) - int(TAILNET.network_address)
    if not 0 <= n < TAILNET.num_addresses:
        raise ValueError("not a Tailscale address")
    body = _b32(n, 5) + _b32(secrets.randbits(95), 19)
    return pretty(body + _check(body))


def pretty(code):
    return "-".join(code[i:i + 5] for i in range(0, len(code), 5))


def tidy(text):
    """What someone typed, as the code's own characters: spaces, dashes and case don't matter, nor O for 0 or I and L for 1."""
    t = re.sub(r"[\s-]+", "", str(text or "")).upper()
    return t.translate(str.maketrans("OIL", "011"))


def looks_like_code(text):
    """A code or a machine's name? The address fills 22 of its 25 bits, so a code starts with 0 to 3; names start with a letter."""
    return str(text or "").strip()[:1] in ("0", "1", "2", "3")


def read_code(text):
    """(the main machine's address, the code without dashes); ValueError in words for a mistyped one."""
    t = tidy(text)
    n = 0
    ok = len(t) == CODE_LEN and all(c in ALPHABET for c in t) and _check(t[:-1]) == t[-1]
    if ok:
        for c in t[:5]:
            n = n * 32 + ALPHABET.index(c)
        ok = n < TAILNET.num_addresses
    if not ok:
        raise ValueError("That isn't a complete code. It has five groups of five letters and digits; check it for a "
                         "typing mistake.")
    return str(ipaddress.ip_address(int(TAILNET.network_address) + n)), t


# ---------- the proof ----------

def _keys(code, name):
    """(client key, server key). The planned name is the salt: a code works for that name only."""
    dk = hashlib.scrypt(read_code(code)[1].encode(), salt=f"treehouse-join:1:{name}".encode(), n=1 << 14, r=8, p=1,
                        dklen=32)
    return tuple(hmac.new(dk, k, hashlib.sha256).digest() for k in (b"client", b"server"))


def verifier(code, name):
    """What the main machine keeps of a code: enough to check a proof and to answer it, not enough to make one."""
    client, server = _keys(code, name)
    return {"stored": hashlib.sha256(client).hexdigest(), "server": server.hex()}


def _mask(stored, data):
    return hmac.new(stored, b"treehouse-join request\n" + data, hashlib.sha256).digest()


def _xor(a, b):
    return bytes(x ^ y for x, y in zip(a, b))


def make_request(op, code, name, ip, key="", host_key="", key_path="", version=""):
    """The body the new machine POSTs to /api/peer/join. op: "check" (the installer: does this code work? changes
    nothing) or "join" (signed with the key it registers, so nobody can register someone else's)."""
    client, _ = _keys(code, name)
    data = sbfed.encode({"v": 1, "kind": "join", "op": op, "name": name, "ip": ip, "main": read_code(code)[0],
                         "nonce": secrets.token_hex(16), "key": key, "host_key": host_key, "version": str(version)[:40]})
    return {"doc": data.decode(), "proof": _xor(client, _mask(hashlib.sha256(client).digest(), data)).hex(),
            "sig": sbfed.sign(data, key_path, NAMESPACE) if key_path else ""}


def peek_name(body):
    """The machine name a request says it is about, before anything is checked: only to find the code's record."""
    try:
        n = json.loads(body["doc"])["name"]
    except (KeyError, TypeError, ValueError):
        return ""
    return n if isinstance(n, str) and NAME_RE.fullmatch(n) else ""


def check_request(body, ver):
    """The request's document when its proof was made with the code `ver` belongs to, else None."""
    try:
        data, proof = body["doc"].encode(), bytes.fromhex(body["proof"])
        stored = bytes.fromhex(ver["stored"])
        if len(data) > MAX_BODY or len(proof) != 32:
            return None
        if not hmac.compare_digest(hashlib.sha256(_xor(proof, _mask(stored, data))).digest(), stored):
            return None
        doc = json.loads(data)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    ok = isinstance(doc, dict) and doc.get("v") == 1 and doc.get("kind") == "join" and doc.get("op") in ("check", "join")
    return doc if ok else None


def signed_by(body, key):
    """Was this request (or answer) signed with `key`?"""
    k = sbfed.clean_key(key)
    if not k or not body.get("sig"):
        return False
    with tempfile.NamedTemporaryFile("w", suffix=".signers") as f:
        f.write(f'machine namespaces="{NAMESPACE}" {sbfed.key_id(k)}\n')
        f.flush()
        return sbfed.verify(body["doc"].encode(), str(body["sig"]), f.name, "machine", NAMESPACE)


def _seal(server, request, data):
    return hmac.new(server, b"treehouse-join answer\n" + hashlib.sha256(request).digest() + data, hashlib.sha256).hexdigest()


def make_answer(ver, body, doc, key_path=""):
    """The main machine's answer to this very request, provable only by whoever keeps the code's verifier."""
    data = sbfed.encode(dict(doc, v=1, kind="join-answer"))
    return {"doc": data.decode(), "proof": _seal(bytes.fromhex(ver["server"]), body["doc"].encode(), data),
            "sig": sbfed.sign(data, key_path, NAMESPACE) if key_path else ""}


def read_answer(code, name, body, ans):
    """The answer's document, or None when it doesn't come from the machine that made the code."""
    try:
        data = ans["doc"].encode()
        want = _seal(_keys(code, name)[1], body["doc"].encode(), data)
        if len(data) > MAX_ANSWER or not hmac.compare_digest(want, str(ans["proof"])):
            return None
        doc = json.loads(data)
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return doc if isinstance(doc, dict) and doc.get("kind") == "join-answer" else None


_opener = []


def post(ip, port, body, timeout=75):
    """(the raw answer, "") or (None, why in words)."""
    if not _opener:      # straight to the tailnet, never a proxy
        _opener.append(urllib.request.build_opener(urllib.request.ProxyHandler({})))
    req = urllib.request.Request(f"http://{ip}:{port}/api/peer/join", data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with _opener[0].open(req, timeout=timeout) as r:
            raw = r.read(MAX_ANSWER * 2 + 1)
        out = json.loads(raw) if len(raw) <= MAX_ANSWER * 2 else None
        return (out, "") if isinstance(out, dict) else (None, "it gave a strange answer")
    except urllib.error.HTTPError as ex:
        ex.close()
        return None, {404: "it isn't waiting for a new machine (the code expired, was cancelled or was used)",
                      429: "it got too many tries; this goes on by itself"}.get(ex.code, f"error {ex.code}")
    except Exception:  # noqa: BLE001 - refused, timeout, bad JSON
        return None, "it doesn't answer"


def ask(op, code, name, ip, port="8090", **kw):
    """One round trip: (the answer's document or None, why there is none)."""
    body = make_request(op, code, name, ip, **kw)
    ans, why = post(read_code(code)[0], port, body)
    if ans is None:
        return None, why
    doc = read_answer(code, name, body, ans)
    if doc is None:
        return None, "it doesn't accept this code for this machine's name"
    if doc.get("key") and not signed_by(ans, doc["key"]):
        return None, "its answer isn't signed with its own key"
    return doc, ""


# ---------- the machine list ----------

def short(key):
    """A key's short fingerprint, for the list and for saying which key a machine trusts."""
    return sbfed.key_print(key)[:16]


def make_list(boxes, me, pins, my_key, book):
    """The main machine's list for its roster and for a new machine: every linked machine whose key is known here.
    `at`: when it joined with a code or was added by command. Machines linked by hand before that have 0: only a machine
    that joined with a code takes those from the list, so existing groups keep what they set up."""
    out = {}
    for name, ip in boxes.items():
        key = my_key if name == me else pins.get(name)
        if not key:
            continue
        rec = (book.get("machines") or {}).get(name) or {}
        same = sbfed.key_id(str(rec.get("key") or "")) == sbfed.key_id(key)
        out[name] = {"ip": ip, "key": sbfed.key_id(key), "at": int(rec.get("at") or 0) if same else 0}
        if same and rec.get("host_key"):
            out[name]["host_key"] = rec["host_key"]
        if same and rec.get("owner_out"):
            out[name]["owner_out"] = True
    return clean_list({"machines": out, "removed": book.get("removed") or {}})


def _num(v):
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v < 1 << 40 else 0


def _tailnet(ip):
    try:
        return ipaddress.ip_address(ip) in TAILNET
    except ValueError:
        return False


def clean_list(d):
    """A list with only well-formed entries, or None. One address or key twice: neither entry counts."""
    if not isinstance(d, dict) or not isinstance(d.get("machines"), dict):
        return None
    out, seen = {}, {}
    for name, e in list(d["machines"].items())[:MAX_MACHINES]:
        key = sbfed.clean_key(e.get("key")) if isinstance(e, dict) else None
        if not NAME_RE.fullmatch(str(name)) or not key or not key.startswith("ssh-ed25519 ") or not _tailnet(e.get("ip")):
            continue
        host = sbfed.clean_key(e.get("host_key"))
        out[name] = {"ip": e["ip"], "key": sbfed.key_id(key), "at": _num(e.get("at")),
                     **({"host_key": sbfed.key_id(host)} if host else {}), **({"owner_out": True} if e.get("owner_out") is True else {})}
        for v in (e["ip"], out[name]["key"]):
            seen.setdefault(v, []).append(name)
    for names in seen.values():
        if len(names) > 1:
            for n in names:
                out.pop(n, None)
    gone = {}
    items = d.get("removed") if isinstance(d.get("removed"), dict) else {}
    for p, r in items.items():
        if PRINT_RE.fullmatch(str(p)) and isinstance(r, dict) and NAME_RE.fullmatch(str(r.get("name"))):
            gone[p] = {"name": r["name"], "at": _num(r.get("at"))}
    newest = sorted(gone, key=lambda p: -gone[p]["at"])[:MAX_REMOVED]
    return {"machines": out, "removed": {p: gone[p] for p in sorted(newest)}}


def plan(lst, boxes, pins, me, frm, everything=False):
    """What a machine changes to match the main machine `frm`'s list: [(what, name, detail)], what in remove | add | move |
    conflict. A pinned key is never replaced: a machine set up anew has a new key, and its old one is in `removed`.
    everything: this machine joined with a code, so its list is the main machine's: machines linked by hand there included, and
    nothing that isn't in it."""
    out, boxes, pins = [], dict(boxes), dict(pins)
    listed = {e["key"] for e in lst["machines"].values()}
    for name, key in sorted(pins.items()):
        if name not in (me, frm) and short(key) in lst["removed"] and sbfed.key_id(key) not in listed:
            out.append(("remove", name, boxes.get(name, "")))
            boxes.pop(name, None)
            pins.pop(name)
        elif everything and name not in (me, frm) and name not in lst["machines"]:
            out.append(("remove", name, boxes.pop(name, "")))
            pins.pop(name)
    for name, e in sorted(lst["machines"].items()):
        if name in (me, frm) or not (everything or e["at"]):
            continue
        other = next((n for n, ip in boxes.items() if ip == e["ip"] and n != name), "")
        if name in pins and sbfed.key_id(pins[name]) != e["key"]:
            out.append(("conflict", name, f"{frm} lists it with another key than the one trusted here"))
        elif other:
            out.append(("conflict", name, f"its address belongs to {other} here"))
        elif name in boxes and boxes[name] != e["ip"]:
            if name in pins:
                out.append(("move", name, e))
            else:
                out.append(("conflict", name, f"{frm} lists it at another address"))
        elif name not in boxes or name not in pins:
            if len(boxes) >= MAX_MACHINES:
                out.append(("conflict", name, "too many machines"))
                continue
            out.append(("add", name, e))
        boxes.setdefault(name, e["ip"])
        pins.setdefault(name, e["key"])
    return out


def follows(pin, me, doc, docs, handover):
    """May this machine, which followed `pin` as the main machine so far, follow the one whose roster is `doc`? Only when `pin` itself
    says, in its own signed roster, that it handed the main role over (or this machine was the main one and handed it over).
    What the other one says about itself never counts: any linked machine can say it."""
    box = doc.get("box")
    if not pin or pin == box:
        return True
    if pin == me:       # its role set by hand, without a hand-over: as if it never followed anyone
        return not handover.get("done") or handover.get("to") == box
    return sbfed.handed_over(pin, doc, (docs or {}).get(pin), peers=docs)


def main_of(pin, me, docs, handover, now):
    """(the machine this secondary follows, or "", what is wrong about it in words). For accounts, settings and the list alike. While
    the one it followed so far says it is the main machine, others who say so too change nothing: otherwise any linked machine
    could stop the rest from hearing the main one, its own removal included."""
    claims = sorted(p for p, d in docs.items() if isinstance(d, dict) and d.get("role") == "primary" and sbfed.fresh(d, now))
    if pin and pin != me and pin in claims:
        rest = [p for p in claims if p != pin]
        return pin, (f"{' and '.join(rest)} also {'says it is' if len(rest) == 1 else 'say they are'} the main machine; this machine "
                     f"goes on following {pin}") if rest else ""
    mains = sbfed.primaries(docs, now)
    if len(mains) > 1:
        return "", f"{' and '.join(mains)} all say they are the main machine: following none of them"
    if not mains:
        return "", ""
    if follows(pin, me, docs[mains[0]], docs, handover):
        return mains[0], ""
    return "", (f"{mains[0]} says it is the main machine, but {pin} hasn't said so: nothing is taken from it (box machines follow {mains[0]} "
                "here accepts it, when the old one is gone for good)")


def owner_may(frm, to, machines):
    """May the owner account's SSH key of machine `frm` sign in on `to`? A machine that joined with a code lets the machines from
    before in; it gets in elsewhere only when that was asked for (owner_out). Two machines from before: as they were
    set up, treehouse adds nothing."""
    f, t = machines.get(frm) or {}, machines.get(to) or {}
    if t.get("at"):
        return not f.get("at") or bool(f.get("owner_out"))
    return bool(f.get("at") and f.get("owner_out"))


# ---------- what each machine says about its links (roster field "links"), and what is missing ----------

def links_of(boxes, me, pins, docs):
    """{machine: {"key": fingerprint trusted here, "ts": its newest roster read here}}"""
    return {n: {"key": short(pins[n]), "ts": int((docs.get(n) or {}).get("ts") or 0)}
            for n in boxes if n != me and n in pins}


def clean_links(d):
    if not isinstance(d, dict):
        return None
    return {n: {"key": v["key"], "ts": _num(v.get("ts"))} for n, v in list(d.items())[:MAX_MACHINES]
            if NAME_RE.fullmatch(str(n)) and isinstance(v, dict) and PRINT_RE.fullmatch(str(v.get("key")))}


def clean_from(d):
    """A roster's `list_from`: whom that machine follows, and why it couldn't take something over. Short plain text: people and
    agents read it on the main machine."""
    d = d if isinstance(d, dict) else {}
    main, why = str(d.get("main") or ""), str(d.get("why") or "")
    return {"main": main if NAME_RE.fullmatch(main) else "", "why": re.sub(r"[^\x20-\x7e]", "", why)[:200]}


def one_way(a, b, doc, key, main):
    """What keeps machine `a` (its roster doc) from working with `b` (whose key is `key`): a gap, or None."""
    links = clean_links(doc.get("links"))
    lf = clean_from(doc.get("list_from"))
    if links is None:
        return gap("old", a, f"{a} runs an older treehouse that can't link with {b} by itself.",
                   f"Update treehouse on {a}: box friends update there.")
    if a != main and lf.get("main") and lf["main"] != main:
        return gap("follows", a, f"{a} takes its list of machines from {lf['main']}, not from {main}.",
                   f"If {main} really is the main machine now, on {a}: box machines follow {main}")
    have = links.get(b)
    if not have:
        why = str(lf.get("why") or "")
        return gap("link", a, f"{a} hasn't linked with {b} yet" + (f": {why}" if why else "."), "")
    if have["key"] != short(key):
        return gap("key", a, f"{a} trusts another key for {b}.",
                   f"If {b} was set up again, on {main}: box machines remove {b}, then box machines add {b}")
    if int(doc.get("ts") or 0) - have["ts"] > 2 * OFF_S:
        return gap("reach", a, f"{a} knows {b} but can't reach it.", "")
    return None


def gap(what, machine, text, fix="", off=False):
    return {"what": what, "machine": machine, "text": text, "fix": fix, "waits_for_machine": off}


def gaps(name, me, boxes, pins, my_key, my_doc, docs, now, online=None):
    """Everything still missing between `name` and the other machines, as the main machine `me` sees it. Empty = complete.
    my_doc: this machine's own newest roster; docs: the others'; online: the machines Tailscale sees now (None: not known, then a
    machine counts as off once its roster is OFF_S old)."""
    def away(n):
        return online is not None and n not in online or now - int((docs.get(n) or {}).get("ts") or 0) > OFF_S
    d = docs.get(name)
    if not isinstance(d, dict) or not pins.get(name):
        return [gap("roster", name, f"{name} hasn't reported to {me} yet.")]
    if away(name):
        return [gap("off", name, f"{name} is off or doesn't answer.", off=True)]
    out = []
    mine = {n: u for n, u in (my_doc.get("users") or {}).items() if u.get("status") == "active" and u.get("home") == me}
    lack = sorted(n for n, u in mine.items() if ((d.get("users") or {}).get(n) or {}).get("uid") != u["uid"])
    if lack:
        out.append(gap("accounts", name, f"{name} doesn't have these accounts yet: {', '.join(lack[:8])}"
                       + (f" and {len(lack) - 8} more" if len(lack) > 8 else "") + "."))
    differs = [k for k in d.get("differs") or [] if isinstance(k, str) and re.fullmatch(r"[A-Z0-9_]{1,40}", k)] \
        if isinstance(d.get("differs"), list) else []
    if differs:
        out.append(gap("settings", name, f"{len(differs)} shared setting{'s differ' if len(differs) > 1 else ' differs'} on {name}: "
                       + ", ".join(differs[:8]) + ".", f"On {name}: the health check says what to change."))
    for peer in boxes:
        if peer == name:
            continue
        doc, key = (my_doc, my_key) if peer == me else (docs.get(peer), pins.get(peer))
        if peer != me and (not isinstance(doc, dict) or away(peer)):
            out.append(gap("off", peer, f"{peer} is off or doesn't answer. It links with {name} by itself when it is back.", off=True))
        elif not key:
            out.append(gap("key", peer, f"{me} doesn't know {peer}'s key yet, so {name} can't trust it."))
        else:
            out += [g for g in (one_way(peer, name, doc, pins[name], me), one_way(name, peer, d, key, me)) if g][:1]
    return out


def verdict(missing, since, now):
    """("joined" | "linking" | "incomplete"): complete, still within the minutes linking takes, or joined with something
    missing. What waits for a machine that is off (or anything that waiting won't change) doesn't count as linking."""
    if not missing:
        return "joined"
    moving = [m for m in missing if m["what"] in ("roster", "accounts", "settings", "link", "reach", "ssh")]
    return "linking" if moving and now - since < GRACE_S else "incomplete"
