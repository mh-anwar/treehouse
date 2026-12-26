"""Tests for lib/sbsecrets.py and hiding in lib/sbme.py. Every key here is made up and put together while the test runs, so nothing
in this file looks like a real one:
    python3 -m unittest tests.test_me_secrets -v"""

import ast
import base64
import io
import json
import lzma
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import unittest
import zlib
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbme  # noqa: E402
import sbsecrets as X  # noqa: E402

ALNUM = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"


def fake(n, seed=1, chars=ALNUM):
    r = random.Random(seed)
    return "".join(r.choice(chars) for _ in range(n - 3)) + "a7K"


def lower(n, seed=1):
    return fake(n, seed, "0123456789abcdef")[:-3] + "a7f"


GH = "gh" + "p_" + fake(36)
PW = "Zebra" + "-Quilt-" + "42!"
PEM = ("-----BEGIN OPENSSH PRIVATE " + "KEY-----\n" + "\n".join(fake(70, i) for i in range(6))
       + "\n-----END OPENSSH PRIVATE " + "KEY-----")

# (what it is, text around it, the secret)
FOUND = [
    ("github", "{}", GH),
    ("github fine-grained", "token {} here", "github_" + "pat_" + fake(80)),
    ("anthropic", "x={}", "sk-" + "ant-api03-" + fake(90)),
    ("openai", "use {}.", "sk-" + "proj-" + fake(60)),
    ("google", "https://x.example/?q=1&k={}", "AI" + "za" + fake(35)),
    ("xai", "{}", "xa" + "i-" + fake(70)),
    ("gitlab", "{}", "gl" + "pat-" + fake(20)),
    ("slack", "'{}'", "xo" + "xb-" + "123456789012-" + fake(24)),
    ("slack hook", "curl https://hooks.slack.com/services/{}", "T0AB12CD3/B0AB12CD3/" + fake(24)),
    ("stripe", "{}", "sk_" + "live_" + fake(24)),
    ("aws id", "{}", "AK" + "IA" + "Z7Q2M4K6T3W5R7B2"),
    ("aws secret", "aws_secret_access_key = {}\n", fake(37) + "/+x"),
    ("tailscale", "--authkey {}", "tskey" + "-auth-" + fake(12) + "-" + fake(24)),
    ("npm", "//registry.npmjs.org/:_authToken={}", "np" + "m_" + fake(36)),
    ("jwt", "{}", "ey" + "J" + fake(20) + ".ey" + "J" + fake(40) + "." + fake(43)),
    ("ssh key", "{}", PEM),
    ("url password", "postgres://bob:{}@db.example.net:5432/app", "s3cr3tpw"),
    ("url password with @", "postgres://bob:{}@db.example.net/app", "p@ss9word"),
    ("bearer", 'curl -H "Authorization: Bearer {}"', fake(32)),
    ("cookie", "Cookie: theme=dark; session={}; a=b", fake(32)),
    ("env", "DB_PASSWORD={}\nNEXT=1", "hunter2"),
    ("env token", "export CF_API_TOKEN={}\n", fake(40)),
    ("json", '{{"password": "{}"}}', "correcthorse9"),
    ("yaml", "db:\n  password: {}\n  port: 5432", "correcthorse9"),
    ("toml", 'client_secret = "{}"', lower(32)),
    ("label, slash, value", "JWT issuer / user:12:3 / JWT secret / {}", lower(64)),
    ("label and value on two lines", "API key\n{}\n", fake(40)),
    ("label and value in a table", "| Client secret | {} |", fake(32)),
    ("name and value apart", '{{"name": "API_KEY", "value": "{}"}}', fake(24)),
    ("sshpass", "sshpass -p {} ssh x@y", PW),
    ("mysql", "mysql -u root -p{} app", "Zebra99"),
    ("curl user", "curl -u bob:{} https://x.example", "Zebra99!"),
    ("sudo", "echo '{}' | sudo -S ls", PW),
    ("flag", "tool --password {} --name x", "Zebra99!"),
    ("said", "my password is {} ok", "Zebra99!"),
    ("said, a word and a number", "pw: {}", "hunter2"),
    ("pin", "the pin is {}", "4821"),
    ("pairing", "Token: {}\n", "QK7ZP2WM4XTC"),
    ("bcrypt", "{}", "$2" + "b$12$" + fake(53)),
    ("signing key", "cache.example.net-1:{}", fake(86) + "=="),
]
KEPT = [
    "673bb14 nixos: the health checks", "commit f4671e3a1b2c3d4e5f60718293a4b5c6d7e8f901",
    "sha256-47DEQpj8HBSa+/TImW+5JCeuQeRkm5NMpJWZG3hSuFU=", "/nix/store/phzh0ymkfypfmmcgcdmj6rhd73iypiax-python3-3.14.10/bin",
    "2be55b30-81a5-4f26-8263-e43b4dc0ee38", "password: string", "password: z.string().min(8)", 'token = request.headers.get("x")',
    "max_tokens=4096", '"input_tokens": 12345', "process.env.API_KEY", "password=args.password", "API_KEY=$FOO", "API_KEY=${{ secrets.API_KEY }}",
    'cache_key="ab12cd34ef56ab12"', '"password": "Password"', "--token TOKEN", "https://host:443/@scope/pkg", "PASSWORD=<your password>",
    "passed=12 failed=3", "API_KEY=\nMODEL=opus-5", "--pass: #4ade80;", '("RESTIC_PASSWORD", "RESTIC_REPOSITORY")', "PWD=/home/ada/x9",
    'fail("NO_API_KEY", "Set a key in 2 steps")', "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ" + fake(40), "SHA256:" + fake(43),
    "secret / commit f4671e3a1b2c3d4e5f60718293a4b5c6d7e8f901", "the secret\nis_a_long_function_name_here(x)", "API key / getting-started-with-keys-2", "password: `${secret}`", "Authorization',\n9f8a7b6c5d4e: next", "the last pass: 7f3ab2c91 pushed", '{"password": "パスワード"}',
    "send the password on stdin: `tool-x9 /dev/stdin`", '"passwd": "shadow"', "upgrade passwd:amd64 1:4.13", "ALL PASS  a1-run-7f3ab2c9-of-d4e5-x9k2", "license_key_id: 12", "the token expired after 30 minutes", "-----BEGIN PRIVATE " + "KEY-----",
]


def hider(*held):
    v = X.Values()
    for x in held:
        v.add(x, "held")
    return X.Hider(b"k" * 32, v)


class Detect(unittest.TestCase):
    def setUp(self):
        self.h = hider()

    def check(self, text, secret, h=None):
        h = h or self.h
        out = h.hide(text)
        self.assertNotIn(secret, out)
        self.assertRegex(out, X.MARK)
        self.assertTrue(X.only_hidden(text, out))
        self.assertEqual(h.hide(out), out)               # a second pass changes nothing
        return out

    def test_found(self):
        for what, around, secret in FOUND:
            with self.subTest(what):
                text = around.format(secret)
                out = self.check(text, secret)
                before, _, after = text.partition(secret)
                self.assertTrue(out.startswith(before) and out.endswith(after), what)      # exactly the secret, no more

    def test_found_inside_json_in_json(self):
        for what, around, secret in FOUND:
            with self.subTest(what):
                once = json.dumps({"cmd": "echo hi\n" + around.format(secret)})
                twice = json.dumps({"text": once})
                for t in (once, twice):
                    out = self.h.hide(t)
                    self.assertNotIn(json.dumps(secret)[1:-1], out)
                    self.assertNotIn(secret, out)
                    json.loads(out)
                    json.loads(json.loads(out)["text"]) if t is twice else None

    def test_found_at_any_depth(self):
        """JSON in JSON, up to six deep, with an escape right before and after the secret."""
        for what, around, secret in FOUND:
            for before in ("\n", "\t", '"', "\\", "\x1b[32m", "/a\n"):
                for after in ("\n", '"', "\\", ""):
                    t = before + around.format(secret) + after
                    for depth in range(1, 7):
                        t = json.dumps({"command": t}, ensure_ascii=depth % 2 == 0)
                        if depth < 3 or before == "\n":
                            x = self.h.hide(t)
                            for _ in range(depth):
                                x = json.loads(x)["command"]
                            self.assertNotIn(secret, x, (what, before, after, depth))

    def test_kept(self):
        for t in KEPT:
            with self.subTest(t):
                self.assertEqual(self.h.hide(t), t)
                self.assertEqual(self.h.hide(json.dumps({"a": t})), json.dumps({"a": t}))

    def test_quotes_and_backslashes_in_a_password(self):
        secret = 'pa"ss\\w0rd!'
        for t in (json.dumps({"password": secret}), json.dumps(json.dumps({"password": secret}))):
            out = self.h.hide(t)
            self.assertNotIn("pa", out.replace("password", ""))
            self.assertNotIn("w0rd", out)
            json.loads(out)

    def test_split_and_wrapped(self):
        self.check("x" * 60 + " " + GH[:12] + "\n" + GH[12:], GH[12:])                    # a narrow terminal
        self.check("\x1b[32m" + GH[:9] + "\x1b[0m" + GH[9:], GH[9:])                      # colour in the middle
        self.check("out: " + GH[:20] + "…", GH[4:20])                                     # the 500-character cut
        self.check("https://x.example/?next=%2Fcb%3Ftoken%3D" + fake(30), fake(30))        # %XX
        b = base64.b64encode(f"DB_PASSWORD={PW}\nGH_TOKEN={GH}\n".encode()).decode()
        self.check("base64 -w0 .env\n" + b, b)
        wrapped = base64.encodebytes(f"A=1\nDB_PASSWORD={PW}\nGH_TOKEN={GH}\nB={'c' * 40}\n".encode()).decode()
        self.check(wrapped, wrapped.splitlines()[0])

    def test_cut_key_blocks(self):
        body = fake(70, 3)
        self.check(PEM[:300], PEM.splitlines()[1])                                         # no end
        self.check("\n".join(PEM.splitlines()[2:]), PEM.splitlines()[3])                   # no start
        self.check("  1\u2192" + PEM.replace("\n", "\n  2\u2192"), PEM.splitlines()[2])     # with line numbers
        self.assertEqual(self.h.hide(body), body)                                          # random text alone is not a key

    def test_held_values(self):
        v = fake(28, 9)
        h = hider(v)
        for t in (f"I ran it with {v} today", json.dumps(json.dumps(v)), "x" * 10 + "\n" + v[:14] + "\n" + v[14:] + "\nnext", v[:16] + "..."):
            self.check(t, v[:14], h)
        self.assertEqual(self.h.hide(f"I ran it with {v} today"), f"I ran it with {v} today")
        short = "Kestrel7"
        self.assertEqual(hider(short).hide("theKestrel70 bird"), "theKestrel70 bird")       # only as a whole word

    def test_tags(self):
        a, b = X.Hider(b"a" * 32), X.Hider(b"b" * 32)
        t = a.hide(GH)
        self.assertEqual(a.hide(f"x {GH} y"), f"x {t} y")                                   # same secret, same tag
        self.assertNotEqual(t, b.hide(GH))                                                  # another account: another tag
        self.assertEqual(json.loads(a.hide(json.dumps(json.dumps({"password": PW}))))[14:], a.hide(json.dumps({"password": PW}))[14:])

    def test_no_runaway(self):
        for t in ("A" * 60000, "a" * 5000, "Aa" * 20000, "a/" * 30000, "\\" * 50000, "password=" * 8000, '"' * 30000, ("-----BEGIN PRIVATE " + "KEY-----\n") * 400,
                  "://" * 20000, "a-" * 20000, "eyJ" * 20000, "a: " * 20000, "\n".join(["A" * 76] * 400), "Cookie: " * 5000, "%41" * 20000,
                  "curl " * 8000, "x@" * 20000, "=" * 40000):
            t0 = time.time()
            self.h.hide(t)
            self.assertLess(time.time() - t0, 8, t[:12])

    def test_replaced(self):
        self.assertEqual(X.replaced("a b c", "a b c"), [])
        self.assertEqual(X.replaced("a SECRET c", "a [hidden:pin:01234567] c"), [("pin", "SECRET")])
        self.assertIsNone(X.replaced("a SECRET c", "a [hidden:pin:01234567] d"))
        self.assertIsNone(X.replaced("a SECRET c d", "a c d"))


class HeldFiles(unittest.TestCase):
    def test_reads_env_and_credentials(self):
        with tempfile.TemporaryDirectory() as home:
            def put(rel, text):
                p = os.path.join(home, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                with open(p, "w") as f:
                    f.write(text)
            put("app/.env", f"PORT=3000\nNODE_ENV=production\nAPI_SECRET={fake(30, 1)}\nHOST=localhost\n")
            put("app/.env.example", f"API_SECRET={fake(30, 2)}\n")
            put("app/node_modules/x/.env", f"API_SECRET={fake(30, 3)}\n")
            put(".codex/auth.json", json.dumps({"tokens": {"access_token": fake(60, 4)}, "account_id": "2be55b30-81a5-4f26-8263-e43b4dc0ee38"}))
            put(".config/tool/service-token", fake(40, 5) + "\n")
            put(".ssh/id_ed25519", PEM + "\n")
            v, where = X.held_values(home)
            for i, there in ((1, True), (2, False), (3, False), (4, True), (5, True)):
                n = {4: 60, 5: 40}.get(i, 30)
                self.assertEqual(fake(n, i) in v.all, there, i)
            self.assertFalse({"3000", "production", "localhost", "2be55b30-81a5-4f26-8263-e43b4dc0ee38"} & set(v.all))
            self.assertIn(PEM.splitlines()[2], v.all)
            self.assertTrue(where[fake(30, 1)].endswith("app/.env"))


def transcript(home, sid="s1", extra=(), box="claude"):
    t = "2027-01-01T00:00:{:02d}Z"
    lines = [
        {"type": "custom-title", "customTitle": f"Fix login with {GH}"},
        {"type": "user", "cwd": "/w", "timestamp": t.format(0), "message": {"content": f"the db is postgres://bob:{PW}@db.example.net/app"}},
        {"type": "assistant", "timestamp": t.format(1), "message": {"model": "m", "content": [
            {"type": "thinking", "thinking": f"{PW} looks weak, walrus"},
            {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": f"echo {GH}", "timeout": 5}}]}},
        {"type": "user", "timestamp": t.format(2), "message": {"content": [
            {"type": "tool_result", "tool_use_id": "a", "content": "y" * 490 + " " + GH + "\n" + "z" * 900}]}},
        *extra,
    ]
    p = os.path.join(home, ".claude/projects/-w", sid + ".jsonl")
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        f.writelines(json.dumps(x) + "\n" for x in lines)
    old = time.time() - 120
    os.utime(p, (old, old))
    return p


def everything(home):
    """Every byte of text ~/me holds: tables, unpacked blobs, raw copies, and the database files as they are."""
    out = []
    con = sbme.connect(sbme.db_path(home), readonly=True)
    for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE '%fts%'").fetchall():
        for row in con.execute(f"SELECT * FROM {name}"):
            for v in row:
                if isinstance(v, bytes):
                    v = zlib.decompress(v).decode()
                out.append(str(v))
    con.close()
    for d, _, fs in os.walk(os.path.join(home, "me")):
        for f in fs:
            with open(os.path.join(d, f), "rb") as g:
                b = g.read()
            out.append((lzma.decompress(b) if f.endswith(".xz") else b).decode("utf-8", "replace"))
    return "\n".join(out)


class Home(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def assertClean(self, home):
        text = everything(home)
        for s in (GH, GH[:20], PW, "Quilt"):
            self.assertNotIn(s, text)


class Stored(Home):
    def test_ingest_hides_everywhere(self):
        p = transcript(self.home)
        with open(p, "rb") as f:
            original = f.read()
        self.assertEqual(sbme.ingest(self.home, "birchbox")["errors"], 0)
        self.assertClean(self.home)
        cols, rows = sbme.sql(self.home, "SELECT t.output, unz(b.output_z), t.input FROM tool_calls t JOIN tool_blobs b USING(sid, seq)")
        tag = sbme.hider(self.home).marker("github-token", GH)
        self.assertEqual(rows[0][0], "y" * 490 + " " + tag + "…")               # the cut went through it
        self.assertEqual(rows[0][1], "y" * 490 + " " + tag + "\n" + "z" * 900)
        self.assertEqual(rows[0][2], f"echo {tag}")
        self.assertEqual(len(sbme.search(self.home, "walrus", thinking=True)), 1)
        self.assertEqual(oct(os.stat(os.path.join(self.home, "me", X.KEY_FILE)).st_mode & 0o777), "0o600")
        with open(p, "rb") as f:
            self.assertEqual(f.read(), original)                               # the agent's own transcript is untouched
        raw = os.path.join(self.home, "me/raw/claude/projects/-w/s1.jsonl.xz")
        with lzma.open(raw, "rt") as f:
            self.assertTrue(all(json.loads(x) for x in f))

    def test_an_older_machine_cannot_bring_them_back(self):
        row = dict.fromkeys(sbme.SESSION_COLS)
        z = base64.b64encode(zlib.compress(("a" * 600 + GH).encode())).decode()
        row.update(id="oakbox:claude:s9", box="oakbox", agent="claude", session="s9", updated=1.0, title=f"use {GH}",
                   messages=[{"seq": 1, "ts": 1, "role": "user", "text": f"db: postgres://bob:{PW}@db.example.net/app and {PW} again"}],
                   tools=[{"seq": 2, "ts": 2, "name": "Bash", "input": f"echo {GH}", "output": "a" * 500 + "…", "dur_s": 1, "is_error": 0,
                           "in_len": 9, "out_len": 640, "input_z": None, "output_z": z},
                          {"seq": 3, "ts": 2, "name": "Bash", "input": "x", "output": "", "dur_s": 1, "is_error": 0,
                           "in_len": 9, "out_len": 640, "input_z": None, "output_z": base64.b64encode(b"not zlib").decode()}])
        sbme.ensure_dir(self.home)
        con = sbme.connect(sbme.db_path(self.home))
        self.assertEqual(sbme.import_lines(con, [json.dumps(row)], sbme.hider(self.home)), 1)
        self.assertEqual(con.execute("SELECT count(*) FROM tool_calls").fetchone()[0], 2)
        con.close()
        self.assertClean(self.home)

    def test_rows_saved_before_hiding_leave_hidden(self):
        sbme.ensure_dir(self.home)
        con = sbme.connect(sbme.db_path(self.home))
        con.execute("INSERT INTO sessions(id, box, agent, session, title, updated) VALUES('birchbox:claude:s1','birchbox','claude','s1',?,5)", (GH,))
        con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES('birchbox:claude:s1',1,1,'user',?)", (f"password={PW}",))
        con.execute("INSERT INTO tool_calls(sid,seq,ts,name,input,output) VALUES('birchbox:claude:s1',2,1,'Bash','ls','')")
        con.execute("INSERT INTO tool_blobs VALUES('birchbox:claude:s1',2,2,30,NULL,?)", (zlib.compress(GH.encode()),))
        con.commit()
        con.close()
        line = "\n".join(sbme.export_since(self.home, 0, "birchbox"))
        self.assertNotIn(GH, line)
        self.assertNotIn(PW, line)
        self.assertNotIn(GH, zlib.decompress(base64.b64decode(json.loads(line)["tools"][0]["output_z"])).decode())

    def test_a_failing_rule_stores_nothing(self):
        transcript(self.home)
        find = X.Hider.find
        X.Hider.find = lambda *a, **k: 1 / 0
        try:
            r = sbme.ingest(self.home, "birchbox")
        finally:
            X.Hider.find = find
        self.assertEqual((r["parsed"], r["errors"]), (0, 1))
        self.assertClean(self.home)

    def test_binary_raw_files_pass_unchanged(self):
        p = os.path.join(self.home, ".claude/projects/-w/s1/tool-results/x.pdf")
        os.makedirs(os.path.dirname(p))
        data = bytes(random.Random(2).randrange(256) for _ in range(50000)) + b"\r\n\x00end"
        with open(p, "wb") as f:
            f.write(data)
        os.utime(p, (1_700_000_000,) * 2)
        sbme.ingest(self.home, "birchbox")
        with lzma.open(os.path.join(self.home, "me/raw/claude/projects/-w/s1/tool-results/x.pdf.xz")) as f:
            self.assertEqual(f.read(), data)

    def test_agree_key(self):
        me = sbme.ensure_dir(self.home)
        old = {"key": "ab" * 32, "made": time.time() - 10 * 86400}
        self.assertEqual(sbme.agree_key(self.home, [lambda: None, lambda: 1 / 1, lambda: {"key": "zz", "made": 1}, lambda: old])["key"], old["key"])
        self.assertEqual(X.load_key(me)["key"], old["key"])
        self.assertEqual(sbme.agree_key(self.home, [lambda: {"key": "cd" * 32, "made": 1}])["key"], old["key"])      # settled

    def test_kit_is_one_file_that_hides(self):
        kit = os.path.join(self.home, "sbme.py")
        with open(kit, "w", encoding="utf-8") as f:
            f.write(sbme.kit())
        transcript(self.home)
        env = {**os.environ, "HOME": self.home, "PYTHONPATH": ""}
        r = subprocess.run([sys.executable, "-I", kit, "ingest", "--box", "ada-laptop"], env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["parsed"], 1)
        self.assertClean(self.home)


class EveryWayIn(Home):
    """An older machine sends its rows as they are. None of it may be stored, whichever way it comes."""
    SID = "oakbox:claude:s1"

    def old_home(self, d, last=130):
        """A ~/me as an older version filled it: the password is named in the first part and stands bare in the last."""
        sbme.ensure_dir(d)
        con = sbme.connect(sbme.db_path(d))
        con.execute("INSERT INTO sessions(id, box, agent, session, title, updated) VALUES(?,'oakbox','claude','s1',?,?)", (self.SID, f"use {GH}", 5.0 + last))
        for i in range(1, last + 1):
            text = f"postgres://bob:{PW}@db.example.net/app" if i == 2 else f"then {PW} worked" if i == 130 else f"line {i}"
            con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,?,1,'user',?)", (self.SID, i, text))
        con.execute("INSERT INTO tool_calls(sid,seq,ts,name,input,output) VALUES(?,?,1,'Bash',?,'')", (self.SID, last + 1, f"echo {GH}"))
        con.execute("INSERT INTO tool_blobs VALUES(?,?,1,600,NULL,?)", (self.SID, last + 1, zlib.compress(("a" * 600 + GH).encode())))
        con.commit()
        con.close()

    def whole(self, src):
        """What `box _me-export` of an older version prints."""
        con = sbme.connect(sbme.db_path(src), readonly=True)
        cols = [r[1] for r in con.execute("PRAGMA table_info(sessions)")]
        d = dict(zip(cols, con.execute("SELECT * FROM sessions").fetchone()))
        d["messages"] = [dict(zip(("seq", "ts", "role", "text"), r)) for r in con.execute("SELECT seq,ts,role,text FROM messages ORDER BY seq")]
        k = ("seq", "ts", "name", "input", "output", "dur_s", "is_error", "in_len", "out_len", "output_z")
        d["tools"] = [dict(zip(k, r)) for r in con.execute(
            "SELECT t.seq,t.ts,t.name,t.input,t.output,t.dur_s,t.is_error,b.in_len,b.out_len,b.output_z FROM tool_calls t JOIN tool_blobs b USING(sid,seq)")]
        for t in d["tools"]:
            t["output_z"] = base64.b64encode(t["output_z"]).decode()
        blocks = sbme._blocks(con, self.SID)
        con.close()
        return d, blocks

    def parts(self, con, src, h):
        """One pull in parts from an older version. Returns the parts it asked for."""
        d, blocks = self.whole(src)
        msgs, tools = d.pop("messages"), d.pop("tools")

        class Src:
            def __init__(self):
                self.lines, self.asked = [json.dumps([EveryWayIn.SID, blocks]) + "\n", "\n"], None

            def write(self, x):
                self.asked = json.loads(x)[EveryWayIn.SID]
                self.lines.append(json.dumps({**d, "blocks": {k: {"messages": [m for m in msgs if m["seq"] // 64 == int(k)],
                                                                  "tools": [t for t in tools if t["seq"] // 64 == int(k)]} for k in self.asked}}))

            def flush(self):
                pass

            def __iter__(self):
                while self.lines:
                    yield self.lines.pop(0)
        s = Src()
        sbme.import_parts(con, s, s, h)
        return s.asked

    def test_nothing_unhidden_is_stored(self):
        for way in ("ingest", "import", "parts"):
            with self.subTest(way), tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as new:
                if way == "ingest":
                    transcript(new)
                    sbme.ingest(new, "birchbox")
                else:
                    self.old_home(old)
                    sbme.ensure_dir(new)
                    con = sbme.connect(sbme.db_path(new))
                    if way == "import":
                        sbme.import_lines(con, [json.dumps(self.whole(old)[0])], sbme.hider(new))
                    else:
                        self.parts(con, old, sbme.hider(new))
                    con.close()
                    self.assertEqual(sbme.stats(new)["messages"], 130)
                self.assertClean(new)

    def test_what_leaves_is_hidden(self):
        """The same rows on this version: `pull` over a fake ssh, in parts and whole, and what crosses the wire."""
        with tempfile.TemporaryDirectory() as old:
            self.old_home(old)
            out = io.StringIO()
            blocks = sbme._blocks(sbme.connect(sbme.db_path(old), readonly=True), self.SID)
            sbme.export_parts(old, 0, "oakbox", io.StringIO(json.dumps({self.SID: ["2"]}) + "\n"), out)      # only the last part, where it stands bare
            self.assertEqual(json.loads(out.getvalue().splitlines()[0])[1], blocks)
            wire = out.getvalue() + "".join(zlib.decompress(base64.b64decode(t["output_z"])).decode() for x in out.getvalue().splitlines()[2:]
                                            for b in json.loads(x)["blocks"].values() for t in b["tools"])
            for s in (GH, PW):
                self.assertNotIn(s, wire)

    def test_named_in_one_part_bare_in_another(self):
        with tempfile.TemporaryDirectory() as old, tempfile.TemporaryDirectory() as new:
            self.old_home(old, last=100)
            sbme.ensure_dir(new)
            con = sbme.connect(sbme.db_path(new))
            h = sbme.hider(new)
            self.assertEqual(self.parts(con, old, h), ["0", "1"])
            self.assertEqual(self.parts(con, old, h), [])                       # hiding doesn't make a part look new
            with sbme.connect(sbme.db_path(old)) as o:                          # the session goes on: bare, in a part of its own
                o.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,190,1,'user',?)", (self.SID, f"then {PW} worked"))
            self.assertEqual(self.parts(con, old, h), ["2"])
            self.assertClean(new)
            # the other way round: bare first, named later
            late = "Heron" + "-Teapot-" + "31!"
            with sbme.connect(sbme.db_path(old)) as o:
                o.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,191,1,'user',?)", (self.SID, f"try {late} walrus"))
            self.assertEqual(self.parts(con, old, h), ["2"])
            with sbme.connect(sbme.db_path(old)) as o:
                o.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,260,1,'user',?)", (self.SID, f"DB_PASSWORD={late}"))
            self.assertEqual(self.parts(con, old, h), ["4"])
            self.assertEqual(self.parts(con, old, h), [])
            con.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
            rows = [t for t, in con.execute("SELECT text FROM messages")]
            con.close()
            self.assertNotIn(late, "".join(rows))
            self.assertEqual(len(sbme.search(new, "walrus")), 1)

    def test_only_one_place_writes_rows(self):
        """A new way in must go through sbme._write, which hides. Anything else that writes these tables fails here."""
        lib = os.path.dirname(sbme.__file__)
        rx = re.compile(r"(?i)(?:INSERT(?: OR \w+)? INTO|REPLACE INTO|UPDATE) +(?:(?:messages|tool_calls|tool_blobs|sessions|t3_threads)\b|\{t(?:able)?\})")
        found = set()
        for f in sorted(os.listdir(lib)):
            p = os.path.join(lib, f)
            if not os.path.isfile(p):
                continue
            with open(p, encoding="utf-8", errors="replace") as g:
                src = g.read()
            if "agents.db" not in src and "sbme" not in src:
                continue
            for fn in ast.walk(ast.parse(src)):
                if isinstance(fn, ast.FunctionDef):
                    for n in ast.walk(fn):
                        if isinstance(n, (ast.Constant, ast.JoinedStr)) and rx.search(ast.unparse(n)):
                            found.add(f"{f}:{fn.name}")
        self.assertEqual(found, self.WRITERS)

    # ingest_t3: thread titles, hidden there; _put and _rest: the clean-up, which writes only what _hide_loaded returned
    WRITERS = {"sbme.py:_write", "sbme.py:ingest_t3", "sbme.py:_put", "sbme.py:_rest"}

class Clean(Home):
    """`box me clean` on a history saved before hiding existed."""

    def setUp(self):
        super().setUp()
        for i in range(4):
            transcript(self.home, f"s{i}")
        transcript(self.home, "teach", [{"type": "user", "timestamp": "2027-01-01T00:00:09Z", "message": {"content": f"DB_PASSWORD={self.TAUGHT}"}}])
        transcript(self.home, "bare", [{"type": "user", "timestamp": "2027-01-01T00:00:09Z", "message": {"content": f"I used {self.TAUGHT} there"}}])
        find, values = X.Hider.find, X.Hider.find_values
        X.Hider.find = X.Hider.find_values = lambda *a, **k: []            # as an older version stored it
        try:
            sbme.ingest(self.home, "birchbox")
        finally:
            X.Hider.find, X.Hider.find_values = find, values
        con = sbme.connect(sbme.db_path(self.home))
        con.execute("DELETE FROM raw_files")
        con.execute("INSERT INTO t3_threads(box, thread_id, title) VALUES('birchbox', 't', ?)", (f"use {GH}",))
        con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES('lost',1,1,'user',?)", (f"password={PW}",))     # no session row
        con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES('gone',1,1,'user',?)", (GH,))
        con.execute("DELETE FROM messages WHERE sid='gone'")                # stays in a free page
        con.commit()
        con.close()
        self.assertIn(GH, everything(self.home))
        sbme._HIDERS.clear()

    TAUGHT = "Osprey" + "-Lantern-" + "77"

    def counts(self):
        return {k: sbme.stats(self.home)[k] for k in ("sessions", "messages", "thinking", "tool_calls", "full_tool_io")}

    def test_clean(self):
        before = self.counts()
        raw = os.path.join(self.home, "me/raw/claude/projects/-w/s1.jsonl.xz")
        mtime = os.stat(raw).st_mtime_ns
        ids = sbme.sql(self.home, "SELECT id, sid, seq FROM messages ORDER BY id")
        r = sbme.clean(self.home, say=lambda t: None)
        self.assertTrue(r["ok"])
        self.assertEqual((r["raw"]["files"], r["raw"]["changed"], r["raw"]["errors"]), (6, 6, 0))
        self.assertClean(self.home)
        self.assertNotIn("Osprey", everything(self.home))                  # also where nothing said it was a password
        self.assertEqual(self.counts(), before)
        self.assertEqual(sbme.sql(self.home, "SELECT id, sid, seq FROM messages ORDER BY id"), ids)
        self.assertEqual(os.stat(raw).st_mtime_ns, mtime)
        self.assertEqual(len(sbme.search(self.home, "walrus", thinking=True)), 6)
        self.assertEqual(sorted(f for f in os.listdir(os.path.join(self.home, "me")) if "clean-tmp" in f or f.endswith(("-wal", "-shm"))), [])
        self.assertEqual(sbme.ingest(self.home, "birchbox")["raw"]["copied"], 0)
        again = sbme.clean(self.home, say=lambda t: None)                   # nothing left to do
        self.assertEqual((again["raw"]["files"], again["sessions"]), (0, r["sessions"]))
        self.assertClean(self.home)

    def test_hidden_lists_without_values(self):
        sbme.clean(self.home, say=lambda t: None)
        with open(os.path.join(self.home, ".env"), "w") as f:
            f.write(f"GH_TOKEN={GH}\n")
        sbme._HIDERS.clear()
        rows = sbme.hidden(self.home)
        gh = next(r for r in rows if r["kind"] == "github-token")
        self.assertEqual((gh["held"], gh["sessions"], gh["machines"], gh["projects"]), ("~/.env", 6, ["birchbox"], ["w"]))
        self.assertTrue(any("password" in r["kind"] and not r["held"] for r in rows))
        self.assertNotIn(PW, json.dumps(rows))

    def test_check_changes_nothing(self):
        r = sbme.clean(self.home, swap=False, say=lambda t: None)
        self.assertGreater(r["hidden"]["github-token"], 6)
        self.assertIn(GH, everything(self.home))
        self.assertFalse([f for f in os.listdir(os.path.join(self.home, "me")) if "clean-tmp" in f])

    def test_stopped_and_refreshed_meanwhile(self):
        load, n = sbme._load, []

        def dies(con, sid):
            n.append(sid)
            if len(n) > 5:
                raise KeyboardInterrupt
            return load(con, sid)
        sbme._load = dies
        try:
            with self.assertRaises(KeyboardInterrupt):
                sbme.clean(self.home, say=lambda t: None)
        finally:
            sbme._load = load
        self.assertIn(GH, everything(self.home))
        transcript(self.home, "s1", [{"type": "user", "timestamp": "2027-01-01T00:00:09Z", "message": {"content": "a pelican came by"}}])
        os.utime(os.path.join(self.home, ".claude/projects/-w/s1.jsonl"), (time.time() - 60,) * 2)
        transcript(self.home, "new")
        sbme.ingest(self.home, "birchbox")
        r = sbme.clean(self.home, say=lambda t: None)
        self.assertEqual(r["sessions"], 8)
        self.assertEqual(len(sbme.search(self.home, "pelican")), 1)
        self.assertClean(self.home)

    def test_a_rule_that_wrecks_text_stops_it(self):
        apply = X.Hider.apply
        X.Hider.apply = lambda self, t, spans: apply(self, t, spans).replace("walrus", "") if spans else t
        try:
            with self.assertRaises(ValueError):
                sbme.clean(self.home, say=lambda t: None)
        finally:
            X.Hider.apply = apply
        self.assertEqual(len(sbme.search(self.home, "walrus", thinking=True)), 6)

    def test_somebody_reading_during_the_swap(self):
        """An open reader keeps the old log alive; swapping then would bring the old text into the new file."""
        con = sbme.connect(sbme.db_path(self.home), readonly=True)
        con.execute("BEGIN")
        con.execute("SELECT count(*) FROM messages").fetchone()
        w = sbme.connect(sbme.db_path(self.home))
        w.execute("INSERT INTO meta VALUES('x','y')")
        w.commit()
        w.close()
        end = sbme._end_log
        with mock.patch.object(sbme, "_end_log", lambda p: end(p, wait=0)), self.assertRaises(RuntimeError):
            sbme.clean(self.home, say=lambda t: None)
        self.assertIn(GH, everything(self.home))                            # not swapped
        con.close()
        sbme.clean(self.home, say=lambda t: None)
        self.assertClean(self.home)

    def test_the_persons_own_files_stay_as_they_are(self):
        """~/me is theirs, raw/ too: `clean` touches only the copies treehouse made."""
        me = os.path.join(self.home, "me")
        mine = ["raw/scan-tmp", "raw/mine.xz", "raw/photos/a.xz", "raw/claude/notes.xz", "raw/claude/projects/-w/diary.xz", "raw/claude/projects/x-tmp",
                "raw/codex/old.jsonl.xz", "raw/claude/projects/-w/tool-results/a.txt", "notes/keys-tmp", "agents.db.bak", "x.clean-tmp"]
        for p in mine:
            os.makedirs(os.path.dirname(os.path.join(me, p)), exist_ok=True)
            with open(os.path.join(me, p), "wb") as f:
                f.write(lzma.compress(GH.encode()) if p.endswith(".xz") else GH.encode())
        os.symlink(os.path.join(me, "raw/mine.xz"), os.path.join(me, "raw/claude/projects/-w/link.jsonl.xz"))
        odd = os.path.join(me, "raw/claude/projects/-w/tool-results/log.xz.txt.xz")           # one of ours, with .xz inside its name
        with open(odd, "wb") as f:
            f.write(lzma.compress(GH.encode()))
        stopped = os.path.join(me, "raw/claude/projects/-w/s1.jsonl.xz.clean-tmp")
        with open(stopped, "w") as f:
            f.write("half")

        def state():
            out = {}
            for p in mine:
                with open(os.path.join(me, p), "rb") as f:
                    out[p] = (f.read(), os.stat(os.path.join(me, p)).st_mtime_ns)
            return out
        for p in [*(os.path.join(me, x) for x in mine), stopped]:
            os.utime(p, (time.time() - 90000,) * 2)
        before = state()
        r = sbme.clean(self.home, say=lambda t: None)
        self.assertEqual(state(), before)
        self.assertEqual((r["raw"]["files"], r["raw"]["errors"]), (7, 0))
        self.assertNotIn(GH, lzma.open(odd, "rt").read())
        self.assertFalse(os.path.exists(stopped))

    def test_needs_disk(self):
        with mock.patch.object(sbme.shutil, "disk_usage", return_value=mock.Mock(free=1000)), self.assertRaises(RuntimeError):
            sbme.clean(self.home, say=lambda t: None)

    def test_waits_for_writers(self):
        con = sbme.connect(sbme.db_path(self.home))
        with self.assertRaises(TimeoutError):
            sbme._lock(os.path.join(self.home, "me"), exclusive=True, wait=0)
        con.close()
        sbme._lock(os.path.join(self.home, "me"), exclusive=True, wait=0).close()


class RepoHasNoSecretLiterals(unittest.TestCase):
    def test_no_secret_literals_in_repo(self):
        """Public repo: fake keys in tests must be built at runtime (e.g. 'ASIA' + '...') so scanners never flag them."""
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pats = [(k, ns, re.compile(p)) for k, ns, p in X._FORMATS] + [
            ("tailscale-key", ("tskey-",), re.compile(r"(?<![A-Za-z0-9])tskey-(?:auth|api|client|scim|webhook)-[A-Za-z0-9_-]+")),
            ("github-token", ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), re.compile(r"(?<![A-Za-z0-9])gh[pousr]_[A-Za-z0-9]{20,}")),
        ]
        bad = []
        for d, dirs, files in os.walk(root):
            dirs[:] = [x for x in dirs if x not in (".git", "__pycache__", "node_modules", "result", "img")]
            for name in files:
                p = os.path.join(d, name)
                if os.path.islink(p) or name.endswith((".pyc", ".png", ".lock")):
                    continue
                with open(p, encoding="utf-8", errors="replace") as f:
                    for n, ln in enumerate(f, 1):
                        lo = ln.lower()
                        for kind, needles, pat in pats:
                            if any(s in lo for s in needles) and pat.search(ln):
                                bad.append(f"{os.path.relpath(p, root)}:{n} ({kind})")
                        if X._PEM.search(ln):
                            bad.append(f"{os.path.relpath(p, root)}:{n} (pem)")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
