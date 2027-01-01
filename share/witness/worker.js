// treehouse Successor witness: Cloudflare Worker + one SQLite-backed Durable Object.
//
// Stores ONLY one small authority record ({epoch, main, members, counter, boot_id, reply_token,
// last_seen_ms, restart_until_ms}). Machines are coded ids (lib/sbwitness.py), never names. Never stores chats, user
// names, or service secrets. /health is public and says only whether a record exists; /view needs a member's signature.
// Machines authenticate with Ed25519 signatures — accepting BOTH OpenSSH `ssh-keygen -Y sign`
// SSHSIG envelopes (namespace "treehouse-successor", matching sharedbox-successor) and raw 64-byte
// base64 Ed25519 signatures. Replies are signed by the witness's own Ed25519 key.

const WAIT_MS_DEFAULT = 600_000;
const RESTART_MAX_MS = 3_600_000;
const NAMESPACE = "treehouse-successor";

function bytesToHex(bytes) {
  return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function b64ToBytes(b64) {
  const bin = atob(b64);
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function bytesToB64(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s);
}

function bytesEqual(a, b) {
  if (a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a[i] ^ b[i];
  return diff === 0;
}

function readSshString(buf, off) {
  if (off + 4 > buf.length) throw new Error("truncated ssh string len");
  const len = ((buf[off] << 24) | (buf[off + 1] << 16) | (buf[off + 2] << 8) | buf[off + 3]) >>> 0;
  if (off + 4 + len > buf.length) throw new Error("truncated ssh string data");
  return [buf.subarray(off + 4, off + 4 + len), off + 4 + len];
}

function encodeSshString(bytes) {
  const out = new Uint8Array(4 + bytes.length);
  const n = bytes.length >>> 0;
  out[0] = (n >>> 24) & 0xff;
  out[1] = (n >>> 16) & 0xff;
  out[2] = (n >>> 8) & 0xff;
  out[3] = n & 0xff;
  out.set(bytes, 4);
  return out;
}

function concatBytes(...parts) {
  const total = parts.reduce((acc, p) => acc + p.length, 0);
  const out = new Uint8Array(total);
  let off = 0;
  for (const p of parts) {
    out.set(p, off);
    off += p.length;
  }
  return out;
}

function extractRawEd25519Pub(storedPub) {
  const s = String(storedPub || "").trim();
  if (s.startsWith("ssh-ed25519 ")) {
    const blob = b64ToBytes(s.split(/\s+/)[1]);
    const [kt, o1] = readSshString(blob, 0);
    if (new TextDecoder().decode(kt) !== "ssh-ed25519") throw new Error("not ed25519");
    const [raw] = readSshString(blob, o1);
    return raw;
  }
  return b64ToBytes(s);
}

async function sha256Hex(str) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str));
  return bytesToHex(new Uint8Array(buf)).slice(0, 32);
}

async function verifySignature(storedPub, payloadStr, sigStr, expectedNamespace = NAMESPACE) {
  try {
    const expectedRawPub = extractRawEd25519Pub(storedPub);
    if (expectedRawPub.length !== 32) return false;
    const key = await crypto.subtle.importKey("raw", expectedRawPub, { name: "Ed25519" }, false, ["verify"]);
    const payloadBytes = new TextEncoder().encode(payloadStr);

    // Path 1: OpenSSH SSHSIG envelope (`ssh-keygen -Y sign -n treehouse-successor`)
    if (typeof sigStr === "string" && sigStr.includes("BEGIN SSH SIGNATURE")) {
      const b64 = sigStr
        .replace(/-----BEGIN SSH SIGNATURE-----/g, "")
        .replace(/-----END SSH SIGNATURE-----/g, "")
        .replace(/\s+/g, "");
      const blob = b64ToBytes(b64);
      const magic = new TextDecoder().decode(blob.subarray(0, 6));
      if (magic !== "SSHSIG") return false;
      const version = ((blob[6] << 24) | (blob[7] << 16) | (blob[8] << 8) | blob[9]) >>> 0;
      if (version !== 1) return false;
      let off = 10;
      const [pubBlob, o1] = readSshString(blob, off); off = o1;
      const [nsBytes, o2] = readSshString(blob, off); off = o2;
      const [resBytes, o3] = readSshString(blob, off); off = o3;
      const [hashAlgBytes, o4] = readSshString(blob, off); off = o4;
      const [sigBlob] = readSshString(blob, off);

      const ns = new TextDecoder().decode(nsBytes);
      if (ns !== expectedNamespace) return false;
      const [pkType, po1] = readSshString(pubBlob, 0);
      if (new TextDecoder().decode(pkType) !== "ssh-ed25519") return false;
      const [sigPubRaw] = readSshString(pubBlob, po1);
      if (!bytesEqual(sigPubRaw, expectedRawPub)) return false;

      const [sigType, so1] = readSshString(sigBlob, 0);
      if (new TextDecoder().decode(sigType) !== "ssh-ed25519") return false;
      const [rawSig] = readSshString(sigBlob, so1);

      const hashAlg = new TextDecoder().decode(hashAlgBytes);
      const webAlg = hashAlg === "sha512" ? "SHA-512" : hashAlg === "sha256" ? "SHA-256" : null;
      if (!webAlg) return false;
      const digest = new Uint8Array(await crypto.subtle.digest(webAlg, payloadBytes));
      const signedData = concatBytes(
        new TextEncoder().encode("SSHSIG"),
        encodeSshString(nsBytes),
        encodeSshString(resBytes),
        encodeSshString(hashAlgBytes),
        encodeSshString(digest)
      );
      return await crypto.subtle.verify("Ed25519", key, rawSig, signedData);
    }

    // Path 2: Raw 64-byte base64 Ed25519 signature over payloadStr
    return await crypto.subtle.verify("Ed25519", key, b64ToBytes(sigStr), payloadBytes);
  } catch {
    return false;
  }
}

// Match the Linux witness: an armored OpenSSH signature checked by ssh-keygen -Y verify.
async function signReply(key, publicBytes, payload) {
  const utf8 = new TextEncoder();
  const text = (s) => encodeSshString(utf8.encode(s));
  const magic = utf8.encode("SSHSIG");
  const fields = concatBytes(text(NAMESPACE), text(""), text("sha512"));
  const hash = new Uint8Array(await crypto.subtle.digest("SHA-512", utf8.encode(payload)));
  const signed = concatBytes(magic, fields, encodeSshString(hash));
  const sig = new Uint8Array(await crypto.subtle.sign("Ed25519", key, signed));
  const sshKey = (bytes) => concatBytes(text("ssh-ed25519"), encodeSshString(bytes));
  const envelope = concatBytes(magic, new Uint8Array([0, 0, 0, 1]),
    encodeSshString(sshKey(publicBytes)), fields, encodeSshString(sshKey(sig)));
  return ["-----BEGIN SSH SIGNATURE-----", ...bytesToB64(envelope).match(/.{1,70}/g),
    "-----END SSH SIGNATURE-----", ""].join("\n");
}

export class SuccessorWitness {
  constructor(state, env) {
    this.state = state;
    this.env = env;
    this.sql = state.storage.sql;
    this.sql.exec(`
      CREATE TABLE IF NOT EXISTS authority (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        json TEXT NOT NULL
      );
      CREATE TABLE IF NOT EXISTS keys (
        name TEXT PRIMARY KEY,
        pub_b64 TEXT NOT NULL
      );
    `);
  }

  _loadAuth() {
    const rows = this.sql.exec("SELECT json FROM authority WHERE id = 1").toArray();
    return rows.length ? JSON.parse(rows[0].json) : null;
  }

  _saveAuth(doc) {
    this.sql.exec(
      "INSERT INTO authority (id, json) VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET json = excluded.json",
      JSON.stringify(doc)
    );
  }

  _getKey(name) {
    const rows = this.sql.exec("SELECT pub_b64 FROM keys WHERE name = ?", name).toArray();
    return rows.length ? rows[0].pub_b64 : null;
  }

  async _keyPair() {
    let pair = await this.state.storage.get("witness_key");
    if (!pair) {
      const kp = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
      pair = {
        priv: await crypto.subtle.exportKey("jwk", kp.privateKey),
        pub: bytesToB64(new Uint8Array(await crypto.subtle.exportKey("raw", kp.publicKey))),
      };
      await this.state.storage.put("witness_key", pair);
    }
    return pair;
  }

  async _signReply(body) {
    // Requests arriving together on first start must see the same key.
    this.keyPromise ??= this._keyPair().catch((error) => { this.keyPromise = null; throw error; });
    const pair = await this.keyPromise;
    const privKey = await crypto.subtle.importKey("jwk", pair.priv, { name: "Ed25519" }, false, ["sign"]);
    const payload = JSON.stringify(body);
    const sig = await signReply(privKey, b64ToBytes(pair.pub), payload);
    return new Response(JSON.stringify({ doc: payload, sig, pub: pair.pub }), {
      headers: { "content-type": "application/json" },
    });
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      const auth = this._loadAuth();
      return this._signReply({
        ok: true,
        ready: Boolean(auth),
      });
    }
    if (request.method !== "POST") {
      return new Response("method not allowed", { status: 405 });
    }
    let envBody;
    try {
      envBody = await request.json();
    } catch {
      return new Response("bad json", { status: 400 });
    }
    const { sender, doc: docStr, sig } = envBody || {};
    if (typeof sender !== "string" || typeof docStr !== "string" || typeof sig !== "string") {
      return new Response("missing signed envelope", { status: 400 });
    }
    let req;
    try {
      req = JSON.parse(docStr);
    } catch {
      return new Response("bad doc", { status: 400 });
    }
    if (!req || typeof req !== "object" || Array.isArray(req)) {
      return new Response("bad request", { status: 400 });
    }
    const binding = req.binding;
    if (!binding || typeof binding.id !== "string" || !/^[a-f0-9]{64}$/.test(binding.id)
        || typeof req.boot_id !== "string" || !req.boot_id || req.boot_id === "unknown" || req.boot_id.length > 128
        || binding.boot !== req.boot_id || binding.sender !== sender || binding.path !== url.pathname) {
      return new Response("missing or incorrect request binding", { status: 400 });
    }
    const reply = (body) => this._signReply({ ...body, binding });
    const requestedMs = Number(req.wait_s ?? 600) * 1000;
    if (!Number.isFinite(requestedMs)) return new Response("invalid wait", { status: 400 });
    const now = Date.now();
    // Bootstrap allowed only once when no authority exists yet (fails closed if BOOTSTRAP_TOKEN is unset!)
    if (url.pathname === "/bootstrap") {
      if (!this.env.BOOTSTRAP_TOKEN || request.headers.get("x-bootstrap-token") !== this.env.BOOTSTRAP_TOKEN) {
        return new Response("forbidden", { status: 403 });
      }
      const { main, members, keys, boot_id } = req;
      if (!main || !Array.isArray(members) || !keys || typeof keys !== "object") {
        return reply({ ok: false, error: "invalid bootstrap payload" });
      }
      // Verify signature and generate reply token BEFORE entering the synchronous check-and-write critical section!
      const senderPub = keys[sender];
      if (!senderPub || !(await verifySignature(String(senderPub), docStr, sig))) {
        return new Response("bad signature", { status: 403 });
      }
      const tok = await sha256Hex(`1:1:${main}:${crypto.randomUUID()}`);
      const commitNow = Date.now();
      // Atomic synchronous critical section (no awaits between _loadAuth and _saveAuth!)
      if (this._loadAuth()) return reply({ ok: false, error: "already initialised" });
      for (const [m, pub] of Object.entries(keys)) {
        this.sql.exec("INSERT OR REPLACE INTO keys (name, pub_b64) VALUES (?, ?)", m, String(pub));
      }
      const auth = {
        v: 1, epoch: 1, main, members: [...new Set([...members, main])].sort(),
        counter: 1, boot_id: String(boot_id || ""), reply_token: tok,
        last_seen_ms: commitNow, restart_until_ms: 0, wait_ms: Math.max(WAIT_MS_DEFAULT, requestedMs),
      };
      this._saveAuth(auth);
      return reply({ ok: true, epoch: auth.epoch, main: auth.main, members: auth.members, counter: auth.counter, reply_token: tok });
    }

    const pub = this._getKey(sender);
    if (!pub || !(await verifySignature(pub, docStr, sig))) {
      return new Response("bad signature", { status: 403 });
    }

    if (url.pathname === "/view") {
      const auth = this._loadAuth();
      if (!auth) return reply({ ok: false, error: "not initialised" });
      return reply({ ok: true, epoch: auth.epoch, main: auth.main, counter: auth.counter,
        members: auth.members, capture: auth.capture || 0, managed: auth.managed === true, restarting: now < auth.restart_until_ms,
        wait_s: (auth.wait_ms || WAIT_MS_DEFAULT) / 1000 });
    }

    if (url.pathname === "/renew") {
      // Pre-compute token BEFORE synchronous read-check-write so no await yields the Durable Object event loop!
      const nextTok = await sha256Hex(`renew:${sender}:${crypto.randomUUID()}`);
      const commitNow = Date.now();
      const auth = this._loadAuth();
      if (!auth) return reply({ ok: false, error: "not initialised" });
      if (sender !== auth.main || Number(req.epoch) !== auth.epoch) {
        return reply({ ok: false, error: "stale epoch or not main", capture: auth.capture || 0, epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      if (!auth.reply_token || req.ack_token !== auth.reply_token) {
        // The last reply may have been lost. Echoing this new token proves the main machine hears replies again; until
        // then the record doesn't count as renewed (counter and last_seen stay).
        auth.reply_token = nextTok;
        this._saveAuth(auth);
        return reply({ ok: false, error: "missing proof of previous reply", challenge: nextTok, epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      auth.managed = req.managed === true;
      auth.counter += 1;
      auth.boot_id = String(req.boot_id || "");
      auth.reply_token = nextTok;
      auth.last_seen_ms = commitNow;
      auth.restart_until_ms = 0;
      this._saveAuth(auth);
      return reply({ ok: true, epoch: auth.epoch, main: auth.main, members: auth.members, counter: auth.counter, reply_token: auth.reply_token });
    }

    if (url.pathname === "/takeover") {
      // Pre-compute token BEFORE synchronous CAS read-check-write so concurrent takeovers can NEVER grant the same epoch!
      const nextTok = await sha256Hex(`takeover:${sender}:${crypto.randomUUID()}`);
      const commitNow = Date.now();
      const auth = this._loadAuth();
      if (!auth) return reply({ ok: false, error: "not initialised" });
      if (req.managed !== true || !auth.managed) return reply({ ok: false, error: "main is not armed" });
      const waitMs = Math.max(WAIT_MS_DEFAULT, auth.wait_ms || 0, requestedMs);
      if (!auth.members.includes(sender) || sender === auth.main) {
        return reply({ ok: false, error: "not eligible", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      if (Number(req.expected_epoch) !== auth.epoch || Number(req.expected_counter) !== auth.counter) {
        return reply({ ok: false, error: "CAS mismatch", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      if (!Number.isFinite(req.observed_wait_s) || req.observed_wait_s * 1000 < waitMs) {
        return reply({ ok: false, error: "candidate wait too short", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      const base = Math.max(auth.last_seen_ms, auth.restart_until_ms || 0);
      if (commitNow - base < waitMs) {
        return reply({ ok: false, error: "silence window not elapsed", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      auth.capture = Number.isSafeInteger(req.capture) ? req.capture : 0;
      auth.epoch += 1;
      auth.main = sender;
      auth.counter = 1;
      auth.boot_id = String(req.boot_id || "");
      auth.reply_token = nextTok;
      auth.last_seen_ms = commitNow;
      auth.restart_until_ms = 0;
      this._saveAuth(auth);
      return reply({ ok: true, epoch: auth.epoch, main: auth.main, members: auth.members, counter: auth.counter, reply_token: auth.reply_token });
    }

    const auth = this._loadAuth();
    if (!auth) return reply({ ok: false, error: "not initialised" });

    if (url.pathname === "/restart") {
      if (sender !== auth.main || Number(req.epoch) !== auth.epoch) {
        return reply({ ok: false, error: "only current main may announce restart" });
      }
      const durMs = Math.max(0, Math.min(Number(req.duration_s || 0) * 1000, RESTART_MAX_MS));
      auth.restart_until_ms = Math.min(now + durMs, auth.last_seen_ms + RESTART_MAX_MS);
      this._saveAuth(auth);
      return reply({ ok: true, restart_until_ms: auth.restart_until_ms });
    }

    if (url.pathname === "/members") {
      if (sender !== auth.main || Number(req.epoch) !== auth.epoch) {
        return reply({ ok: false, error: "only current main may update members" });
      }
      const mems = [...new Set((req.members || []).map(String))].sort();
      if (!mems.includes(auth.main)) return reply({ ok: false, error: "main must stay in members" });
      auth.members = mems;
      if ("wait_s" in req) auth.wait_ms = Math.max(WAIT_MS_DEFAULT, requestedMs);
      if (req.keys && typeof req.keys === "object") {
        for (const [m, pubB64] of Object.entries(req.keys)) {
          this.sql.exec("INSERT OR REPLACE INTO keys (name, pub_b64) VALUES (?, ?)", m, String(pubB64));
        }
      }
      this._saveAuth(auth);
      return reply({ ok: true, members: auth.members });
    }

    return new Response("not found", { status: 404 });
  }
}

export { verifySignature };

export default {
  async fetch(request, env) {
    const id = env.WITNESS.idFromName("treehouse-successor-v1");
    return env.WITNESS.get(id).fetch(request);
  },
};
