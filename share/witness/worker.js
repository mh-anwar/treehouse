// treehouse Successor witness: Cloudflare Worker + one SQLite-backed Durable Object.
//
// Stores ONLY one small authority record ({epoch, main, members, counter, boot_id, reply_token,
// last_seen_ms, restart_until_ms}). Never stores chats, user names, or service secrets.
// Machines authenticate with Ed25519 signatures (WebCrypto Ed25519); replies are signed by the
// witness's own Ed25519 key generated inside the Durable Object.

const WAIT_MS_DEFAULT = 600_000;
const RESTART_MAX_MS = 3_600_000;

function hexToBytes(hex) {
  const out = new Uint8Array(hex.length / 2);
  for (let i = 0; i < out.length; i++) out[i] = parseInt(hex.slice(i * 2, i * 2 + 2), 16);
  return out;
}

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

async function sha256Hex(str) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(str));
  return bytesToHex(new Uint8Array(buf)).slice(0, 32);
}

async function verifyEd25519(rawPubKeyB64, payloadStr, sigB64) {
  try {
    const key = await crypto.subtle.importKey(
      "raw",
      b64ToBytes(rawPubKeyB64),
      { name: "Ed25519" },
      false,
      ["verify"]
    );
    return await crypto.subtle.verify(
      "Ed25519",
      key,
      b64ToBytes(sigB64),
      new TextEncoder().encode(payloadStr)
    );
  } catch {
    return false;
  }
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

  async _signReply(body) {
    let pair = await this.state.storage.get("witness_key");
    if (!pair) {
      const kp = await crypto.subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
      pair = {
        priv: await crypto.subtle.exportKey("jwk", kp.privateKey),
        pub: bytesToB64(new Uint8Array(await crypto.subtle.exportKey("raw", kp.publicKey))),
      };
      await this.state.storage.put("witness_key", pair);
    }
    const privKey = await crypto.subtle.importKey("jwk", pair.priv, { name: "Ed25519" }, false, ["sign"]);
    const payload = JSON.stringify(body);
    const sig = await crypto.subtle.sign("Ed25519", privKey, new TextEncoder().encode(payload));
    return new Response(JSON.stringify({ doc: payload, sig: bytesToB64(new Uint8Array(sig)), pub: pair.pub }), {
      headers: { "content-type": "application/json" },
    });
  }

  async fetch(request) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      const auth = this._loadAuth();
      return this._signReply({
        ok: true,
        epoch: auth ? auth.epoch : 0,
        main: auth ? auth.main : "",
        counter: auth ? auth.counter : 0,
        members: auth ? auth.members : [],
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
    const now = Date.now();
    // Bootstrap allowed only once when no authority exists yet (requires setup token header)
    if (url.pathname === "/bootstrap") {
      if (this._loadAuth()) return this._signReply({ ok: false, error: "already initialised" });
      if (this.env.BOOTSTRAP_TOKEN && request.headers.get("x-bootstrap-token") !== this.env.BOOTSTRAP_TOKEN) {
        return new Response("forbidden", { status: 403 });
      }
      const { main, members, keys, boot_id } = req;
      if (!main || !Array.isArray(members) || !keys || typeof keys !== "object") {
        return this._signReply({ ok: false, error: "invalid bootstrap payload" });
      }
      for (const [m, pub] of Object.entries(keys)) {
        this.sql.exec("INSERT OR REPLACE INTO keys (name, pub_b64) VALUES (?, ?)", m, String(pub));
      }
      const pub = this._getKey(sender);
      if (!pub || !(await verifyEd25519(pub, docStr, sig))) {
        return new Response("bad signature", { status: 403 });
      }
      const tok = await sha256Hex(`1:1:${main}:${crypto.randomUUID()}`);
      const auth = {
        v: 1, epoch: 1, main, members: [...new Set([...members, main])].sort(),
        counter: 1, boot_id: String(boot_id || ""), reply_token: tok,
        last_seen_ms: now, restart_until_ms: 0,
      };
      this._saveAuth(auth);
      return this._signReply({ ok: true, epoch: auth.epoch, main: auth.main, members: auth.members, counter: auth.counter, reply_token: tok });
    }

    const pub = this._getKey(sender);
    if (!pub || !(await verifyEd25519(pub, docStr, sig))) {
      return new Response("bad signature", { status: 403 });
    }
    const auth = this._loadAuth();
    if (!auth) return this._signReply({ ok: false, error: "not initialised" });

    if (url.pathname === "/renew") {
      if (sender !== auth.main || Number(req.epoch) !== auth.epoch) {
        return this._signReply({ ok: false, error: "stale epoch or not main", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      const sameBoot = String(req.boot_id || "") === String(auth.boot_id || "");
      if (sameBoot && String(req.ack_token || "") !== String(auth.reply_token || "")) {
        return this._signReply({ ok: false, error: "missing proof of previous reply", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      auth.counter += 1;
      auth.boot_id = String(req.boot_id || "");
      auth.reply_token = await sha256Hex(`${auth.epoch}:${auth.counter}:${auth.main}:${crypto.randomUUID()}`);
      auth.last_seen_ms = now;
      auth.restart_until_ms = 0;
      this._saveAuth(auth);
      return this._signReply({ ok: true, epoch: auth.epoch, main: auth.main, members: auth.members, counter: auth.counter, reply_token: auth.reply_token });
    }

    if (url.pathname === "/takeover") {
      const waitMs = Math.max(WAIT_MS_DEFAULT, Number(req.wait_s || 600) * 1000);
      if (!auth.members.includes(sender) || sender === auth.main) {
        return this._signReply({ ok: false, error: "not eligible", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      if (Number(req.expected_epoch) !== auth.epoch || Number(req.expected_counter) !== auth.counter) {
        return this._signReply({ ok: false, error: "CAS mismatch", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      if (Number(req.observed_wait_s || 0) * 1000 < waitMs) {
        return this._signReply({ ok: false, error: "candidate wait too short", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      const base = Math.max(auth.last_seen_ms, auth.restart_until_ms || 0);
      if (now - base < waitMs) {
        return this._signReply({ ok: false, error: "silence window not elapsed", epoch: auth.epoch, main: auth.main, counter: auth.counter, members: auth.members });
      }
      auth.epoch += 1;
      auth.main = sender;
      auth.counter = 1;
      auth.boot_id = String(req.boot_id || "");
      auth.reply_token = await sha256Hex(`${auth.epoch}:1:${sender}:${crypto.randomUUID()}`);
      auth.last_seen_ms = now;
      auth.restart_until_ms = 0;
      this._saveAuth(auth);
      return this._signReply({ ok: true, epoch: auth.epoch, main: auth.main, members: auth.members, counter: auth.counter, reply_token: auth.reply_token });
    }

    if (url.pathname === "/restart") {
      if (sender !== auth.main || Number(req.epoch) !== auth.epoch) {
        return this._signReply({ ok: false, error: "only current main may announce restart" });
      }
      const durMs = Math.max(0, Math.min(Number(req.duration_s || 0) * 1000, RESTART_MAX_MS));
      auth.restart_until_ms = Math.min(now + durMs, auth.last_seen_ms + RESTART_MAX_MS);
      this._saveAuth(auth);
      return this._signReply({ ok: true, restart_until_ms: auth.restart_until_ms });
    }

    if (url.pathname === "/members") {
      if (sender !== auth.main || Number(req.epoch) !== auth.epoch) {
        return this._signReply({ ok: false, error: "only current main may update members" });
      }
      const mems = [...new Set((req.members || []).map(String))].sort();
      if (!mems.includes(auth.main)) return this._signReply({ ok: false, error: "main must stay in members" });
      auth.members = mems;
      if (req.keys && typeof req.keys === "object") {
        for (const [m, pubB64] of Object.entries(req.keys)) {
          this.sql.exec("INSERT OR REPLACE INTO keys (name, pub_b64) VALUES (?, ?)", m, String(pubB64));
        }
      }
      this._saveAuth(auth);
      return this._signReply({ ok: true, members: auth.members });
    }

    return new Response("not found", { status: 404 });
  }
}

export default {
  async fetch(request, env) {
    const id = env.WITNESS.idFromName("treehouse-successor-v1");
    return env.WITNESS.get(id).fetch(request);
  },
};
