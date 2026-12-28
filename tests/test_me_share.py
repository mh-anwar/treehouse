"""Tests for lib/sbmeshare.py (`box me share`). Made-up people, machines and keys in a temp home:
    python3 -m unittest tests.test_me_share -v"""

import json
import os
import sys
import tempfile
import time
import unittest
import zlib
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbme  # noqa: E402
import sbmeshare  # noqa: E402

GH = "gh" + "p_" + "Zk4Qw7Rt2Yu9Pa3Sd6Fg8Hj1Kl5Xc0Vb4Nm7"
ODD = "Zk4Qw7Rt2Yu9Pa3Sd6Fg8Hj1Kl5Xc"


class P:
    def __init__(self, name, full, d):
        self.pw_name, self.pw_gecos, self.pw_dir, self.pw_uid = name, full, d, 1000


class Share(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        sbme.ensure_dir(self.home)
        self.con = sbme.connect(sbme.db_path(self.home))
        self.con.execute("INSERT INTO sessions(id,box,agent,session,path,updated) VALUES('birchbox:claude:old','birchbox','claude','old','/home/ada/.claude/projects/p/old.jsonl',1)")
        people = mock.patch.object(sbmeshare.pwd, "getpwall", return_value=[P("ada", "Ada Quimby", self.home), P("bobby", "Bobby Tarrow", "/home/bobby")])
        people.start()
        self.addCleanup(people.stop)
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.con.close)

    def add(self, sid, texts, cwd="/home/ada/shop", tools=(), title="Fix the cart", parent=None):
        i = f"birchbox:claude:{sid}"
        self.con.execute("INSERT INTO sessions(id,box,agent,session,parent,cwd,title,started,updated,active_s) VALUES(?,'birchbox','claude',?,?,?,?,?,1,9)",
                         (i, sid, parent, cwd, title, time.time() - 60))
        for n, t in enumerate(texts, 1):
            self.con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,?,?,?,?)", (i, n, time.time(), "thinking" if t.startswith("hmm") else "user", t))
        for n, (a, b) in enumerate(tools, 100):
            self.con.execute("INSERT INTO tool_calls(sid,seq,ts,name,input,output,is_error) VALUES(?,?,?,'Bash',?,'',0)", (i, n, time.time(), a[:20]))
            z = zlib.compress(json.dumps({"command": a, "timeout": 5}).encode())
            self.con.execute("INSERT INTO tool_blobs VALUES(?,?,1,1,?,?)", (i, n, z, zlib.compress(b.encode())))
        self.con.commit()

    def share(self, *ids, **kw):
        rows = sbmeshare.by_id(self.con, ids or [r[0] for r in self.con.execute("SELECT id FROM sessions WHERE id NOT LIKE '%old' ORDER BY id")])
        r = sbmeshare.draft(self.home, rows, self.con, **kw)
        text = ""
        for f in r["files"]:
            with open(os.path.join(r["folder"], f), encoding="utf-8") as g:
                text += g.read()
        with open(r["preview"], encoding="utf-8") as g:
            seen = g.read()
        self.assertTrue(all(json.loads(x) for x in text.splitlines()))
        return r, text, seen

    def test_only_the_conversation(self):
        self.add("s1", ["hello there", "hmm, a walrus"], tools=[("cat notes.txt", "a customer list")])
        r, text, seen = self.share()
        for gone in ("customer list", "notes.txt", "walrus", "/shop"):
            self.assertNotIn(gone, text + seen)
        self.assertIn('"tool": "Bash"', text)
        self.assertEqual(r["files"], ["chat-1.draft.jsonl"])
        self.assertIn("hello there", seen)
        r, text, _ = self.share(commands=True, thinking=True)
        self.assertIn("cat notes.txt", text)
        self.assertIn("walrus", text)
        self.assertNotIn("customer list", text)

    def test_who_and_where_go(self):
        gone = {"Ada": "Hi, I'm Ada", "quimby": "ada.quimby@example.net", "0134": "+1 415 555 0134", "555.0155": "call 415.555.0155", "4155550166": "or 4155550166",
                "900123": "07700 900123", "100.64": "ssh ada@100.64.0.7", "birchbox": "on birchbox", "tail1234": "x.tail1234.ts.net", "fd7a": "fd7a:115c:a1e0::1",
                "aa:bb": "aa:bb:cc:dd:ee:0f", GH: f"key {GH}", ODD: f"blob {ODD}", "four plain": 'the password is "four plain words here"', "correct horse": "my password is correct horse battery, ok",
                "2be55b30": "id 2be55b30-81a5-4f26-8263-e43b4dc0ee38", "4111": "card 4111 1111 1111 1111", "DE89": "IBAN DE89 3704 0044 0532 0130 00", "Elm": "at 12 Elm Street, Apt 4",
                "Lindenweg": "Lindenweg 7", "1990": "born 3 May 1990", "998877": "student number 9988776", "secret-plans": "github.com/adaq/secret-plans", "adaq": "see github.com/adaq/x",
                "quimbyshop": "https://www.quimbyshop.com/cart", "100-64-0-9": "host ip-100-64-0-9", "attic": "ssh attic", "/home/ada": "cat /home/ada/shop/x"}
        self.add("s1", list(gone.values()) + ["127.0.0.1 version 3.14.10 commit f4671e3 at 12:30:45, see github.com and docs.python.org, app/home/page.tsx"])
        r, text, seen = self.share()
        for g in gone:
            self.assertNotIn(g.lower(), (text + seen).lower(), g)
        for kept in ("127.0.0.1", "3.14.10", "f4671e3", "12:30:45", "/home/user/shop/x", "Fix the cart", "docs.python.org", "app/home/page.tsx", "[removed:secret:1]"):
            self.assertIn(kept, text)
        self.assertNotIn(sbme.hider(self.home).tag(GH), text)                 # tags would link two files

    def test_behind_json_escapes(self):
        cmd = "cd x\n/home/ada/bin/run\nAda says\tBobby\nbirchbox\nfd7a:115c:a1e0::1"
        self.add("s1", [json.dumps({"a": json.dumps({"b": cmd})}), "x\\nAda"], tools=[(cmd, "")])
        _, text, seen = self.share(commands=True)
        for gone in ("ada", "bobby", "birchbox", "fd7a"):
            self.assertNotIn(gone, (text + seen).lower())

    def test_the_second_look_doesnt_trust_the_first(self):
        for t in ("so\\nAda came", "a\\\\nBOBBY", "José Núñez", "write to eve@example.org", "x\\n/home/cleo/y", GH):
            self.con.execute("DELETE FROM messages")
            self.con.execute("DELETE FROM sessions WHERE session='s1'")
            self.add("s1", [t])
            sbmeshare.private_set(self.home, "words", "José Núñez")
            with self.subTest(t), mock.patch.object(sbmeshare.Scrub, "__call__", lambda self, t: t), self.assertRaises(RuntimeError):
                self.share()
            self.assertEqual(os.listdir(os.path.join(self.home, "me", "sessions-to-share")), [])

    def test_names_to_look_at(self):
        self.add("s1", ["please ask Wendell Marsh about it, and José Núñez, and محمد"], tools=[("echo 'x\nInge Lund'", "")])
        r, *_ = self.share(commands=True)
        for n in ("Wendell Marsh", "José Núñez", "محمد", "Inge Lund"):
            self.assertIn(n, r["look_at"])
        sbmeshare.private_set(self.home, "words", "Wendell")
        self.assertNotIn("Wendell", self.share()[1])
        sbmeshare.private_set(self.home, "words", "falcon")
        self.add("s2", ["the Falconry shop"])
        self.assertNotIn("alcon", self.share()[1])

    def test_private_and_other_peoples_data_stay_out(self):
        self.add("s1", ["about cats"])
        self.add("s2", ["about dogs"], cwd="/home/bobby/diary")
        self.add("s3", ["about owls"], cwd="/home/ada/taxes/2026")
        self.add("s4", ["about foxes"], cwd="/home/cleo/shop")                  # no account here, and this history was never made there
        self.add("s5", ["about bees"], tools=[("box msg inbox", ""), ("x\ncat /home/bobby/x", ""), ("cat /home/cleo/y", ""), ("ls cart.py", "")])
        self.add("s6", ["about ants"])
        self.add("s7", ["about ants' helper"], parent="s6")
        self.add("s8", ["about its helper"], parent="s7")
        sbmeshare.private_set(self.home, "projects", "taxes")
        sbmeshare.private_set(self.home, "sessions", "s6")
        r, text, _ = self.share(commands=True)
        self.assertEqual((r["sessions"], r["private"], r["others"], r["commands_left_out"]), (2, 4, 2, 3))
        for gone in ("dogs", "owls", "foxes", "ants", "helper", "bobby", "cleo"):
            self.assertNotIn(gone, text.lower())
        self.assertIn("cart.py", text)

    def test_web_paths_are_no_home_folders(self):
        self.add("s1", ["app/home/page.tsx"], tools=[("cat app/\\(staff\\)/home/page.tsx src/[org]/home/x.ts", "")])
        self.assertIn("/home/page.tsx", self.share(commands=True)[1])

    def test_marks_from_several_machines(self):
        with tempfile.TemporaryDirectory() as other:
            sbmeshare.private_set(self.home, "words", "falcon")
            a = sbmeshare.private_set(other, "projects", "taxes")
            sbmeshare.merge_private(self.home, a)
            self.assertEqual(sbmeshare.private_list(self.home), {"sessions": [], "projects": ["taxes"], "words": ["falcon"]})
            b = sbmeshare.private_set(self.home, "projects", "taxes", on=False)       # the newest says
            sbmeshare.merge_private(other, b)
            self.assertEqual(sbmeshare.private_list(other), sbmeshare.private_list(self.home))
            self.assertEqual(sbmeshare.private_list(other)["projects"], [])
        with open(os.path.join(sbme.me_dir(self.home), ".never-shared.json"), "w") as f:
            f.write("{broken")
        self.add("s1", ["x"])
        with self.assertRaises(RuntimeError):                                    # never as if nothing were marked
            self.share()

    def test_marks_reach_every_machine(self):
        """me_private_sync over a fake ssh to two machines, one of them down later."""
        import subprocess
        box = sbtestenv.load_box()
        import sbboxprojects as mod
        with tempfile.TemporaryDirectory() as oak, tempfile.TemporaryDirectory() as fir:
            homes, down = {"oakbox": oak, "firbox": fir}, set()
            sbmeshare.private_set(fir, "words", "falcon")
            sbmeshare.private_set(self.home, "projects", "taxes")

            def ssh(argv, input="", **kw):
                name = argv[-3]
                if name in down:
                    return subprocess.CompletedProcess(argv, 255, "", "no route")
                return subprocess.CompletedProcess(argv, 0, json.dumps(sbmeshare.merge_private(homes[name], json.loads(input))), "")
            with mock.patch.object(mod, "HOME", self.home), mock.patch.object(mod, "projects_peers", lambda: {n: n for n in homes}), \
                    mock.patch.object(mod.subprocess, "run", ssh):
                self.assertEqual(mod.me_private_sync(True), {})
                for h in (self.home, oak, fir):
                    self.assertEqual(sbmeshare.private_list(h), {"sessions": [], "projects": ["taxes"], "words": ["falcon"]})
                down.add("oakbox")
                self.assertEqual(mod.me_private_sync(False), {"oakbox": "can't be reached"})
                with tempfile.TemporaryDirectory() as second, mock.patch.object(mod, "me_more", lambda: [second]):
                    sbmeshare.private_set(second, "words", "heron")        # a second home of the same account
                    mod.me_private_sync(False)
                self.assertIn("heron", sbmeshare.private_list(self.home)["words"])
                self.assertIn("heron", sbmeshare.private_list(fir)["words"])
                with self.assertRaises(SystemExit):               # a mark made there could be missing: no sharing
                    mod.me_private_sync(True)
        self.assertTrue(box)

    def test_an_empty_request_is_no_answer_not_a_crash(self):
        """A machine whose ssh connection broke before the request arrived got nothing on stdin, and `box _me-private`
        crashed. Now it says no request arrived and exits 1, which the sender already counts as "can't be reached"."""
        import io
        box = sbtestenv.load_box()
        for sent in ("", "not json", '{"marks": []}'):
            with mock.patch.object(sys, "stdin", io.StringIO(sent)), self.assertRaises(SystemExit) as cm:
                box.stdin_json("_me-private", list)
            self.assertIn("no request arrived", str(cm.exception.code))
        with mock.patch.object(sys, "stdin", io.StringIO('{"dry_run": true}')):
            self.assertEqual(box.stdin_json("_pass"), {"dry_run": True})

    def test_a_project_is_private_by_its_name(self):
        """Another account's home, a T3 worktree, other capitals, a trailing slash: the same project."""
        for n, cwd in enumerate(("/home/ada/taxes", "/home/adaq/taxes/2026", "/home/ada/.t3/worktrees/taxes/t3-1b5c", "/home/ada/Taxes/", "/home/ada/taxes-wt", "/home/ada/shop")):
            self.add(f"p{n}", ["x"], cwd=cwd)
        for mark in ("/home/ada/taxes", "taxes/", "Taxes", "/home/adaq/.t3/worktrees/taxes/x", "/Users/ada/taxes", "~/taxes"):
            with self.subTest(mark):
                sbmeshare.private_set(self.home, "projects", mark)
                self.assertEqual(sbmeshare.covers(self.home, self.con), [("projects", mark, 5)])       # taxes-wt too
                sbmeshare.private_set(self.home, "projects", mark, on=False)
        for n, cwd in enumerate(("/home/ada/work/taxes", "/home/ada/work/taxes-wt", "/home/ada/work/shop")):
            self.add(f"w{n}", ["x"], cwd=cwd)
        sbmeshare.private_set(self.home, "projects", "/home/ada/work/taxes")                    # in a subfolder: its worktree and copies too
        self.assertEqual(sbmeshare.covers(self.home, self.con), [("projects", "/home/ada/work/taxes", 7)])
        sbmeshare.private_set(self.home, "projects", "/home/ada/work/taxes", on=False)
        sbmeshare.private_set(self.home, "projects", "taxs")
        sbmeshare.private_set(self.home, "words", "100%_x")
        self.assertEqual([n for *_, n in sbmeshare.covers(self.home, self.con)], [0, 0])
        self.assertEqual(sbmeshare.private_sessions({"sessions": [], "projects": ["taxes"], "words": []}, sbmeshare.all_rows(self.con)) & {"birchbox:claude:p5"}, set())

    def test_the_yes(self):
        folder = os.path.join(self.home, "me", "sessions-to-share")
        self.add("s1", ["about cats and Falconry"], cwd="/home/ada/pets")
        self.add("s2", ["about dogs"])
        r, *_ = self.share("s1", "s2")
        self.assertEqual({oct(os.stat(os.path.join(d, f)).st_mode & 0o777) for d, _, fs in os.walk(folder) for f in fs}, {"0o600"})
        self.assertEqual(oct(os.stat(r["folder"]).st_mode & 0o777), "0o700")
        with self.assertRaises(RuntimeError):
            sbmeshare.ready(self.home, "../x", self.con)
        done = sbmeshare.ready(self.home, r["name"], self.con)
        self.assertEqual([os.path.basename(p) for p in done], ["chat-1.jsonl", "chat-2.jsonl"])
        self.assertEqual(sorted(os.listdir(r["folder"])), [".about.json", "chat-1.jsonl", "chat-2.jsonl"])          # the preview is gone
        for kind, what in (("sessions", "s1"), ("projects", "pets"), ("words", "falcon")):                          # marked after the preview
            with self.subTest(kind):
                d, *_ = self.share("s1", "s2")
                sbmeshare.private_set(self.home, kind, what)
                self.assertEqual([(n, was) for n, was, _ in sbmeshare.holds_private(self.home, self.con)], sorted([(r["name"], True), (d["name"], False)]))
                with self.assertRaisesRegex(RuntimeError, "marked private"):
                    sbmeshare.ready(self.home, d["name"], self.con)
                sbmeshare.private_set(self.home, kind, what, on=False)
                sbmeshare.drop(self.home, d["name"])
                self.assertFalse(os.path.exists(d["folder"]))
        for f in ("chat-1.draft.jsonl", "preview.txt"):                                                              # either one changed
            d, *_ = self.share("s2")
            with open(os.path.join(d["folder"], f), "a") as g:
                g.write("more\n")
            with self.assertRaisesRegex(RuntimeError, "changed"):
                sbmeshare.ready(self.home, d["name"], self.con)
        with open(os.path.join(d["folder"], "my notes.txt"), "w") as g:
            g.write("mine")
        sbmeshare.drop(self.home, d["name"])
        self.assertEqual(os.listdir(d["folder"]), ["my notes.txt"])                                                  # never the person's own file

    def test_only_a_cleaned_history(self):
        self.add("s1", ["about cats"])
        self.con.execute("DELETE FROM meta WHERE k='hidden'")                   # saved before secrets were hidden
        with self.assertRaisesRegex(RuntimeError, "box me clean"):
            self.share()
        self.con.commit()
        self.con.close()
        sbme.clean(self.home, say=lambda t: None)
        self.con = sbme.connect(sbme.db_path(self.home))
        self.share()
        self.con.execute("UPDATE meta SET v='1' WHERE k='hidden'")              # cleaned with older rules
        with self.assertRaisesRegex(RuntimeError, "box me clean"):
            self.share()

    def test_a_mark_survives_an_off_from_a_clock_ahead(self):
        """Only the other machine has that "off", from tomorrow: the new mark still counts, there too."""
        import argparse
        import contextlib
        import io
        import subprocess
        sbtestenv.load_box()
        import sbboxprojects as mod
        with tempfile.TemporaryDirectory() as oak:
            sbmeshare.merge_private(oak, [{"kind": "words", "what": "falcon", "on": False, "at": time.time() + 86400}])

            def ssh(argv, input="", **kw):
                return subprocess.CompletedProcess(argv, 0, json.dumps(sbmeshare.merge_private(oak, json.loads(input))), "")
            a = argparse.Namespace(word=["falcon"], project=None, args=[], off=False, json=False)
            with mock.patch.object(mod, "HOME", self.home), mock.patch.object(mod, "projects_peers", lambda: {"oakbox": "oakbox"}), \
                    mock.patch.object(mod, "me_more", lambda: []), mock.patch.object(mod.subprocess, "run", ssh), contextlib.redirect_stdout(io.StringIO()) as out:
                mod.cmd_me_private(a)
                self.assertIn("word falcon", out.getvalue())
                for h in (self.home, oak):
                    self.assertEqual(sbmeshare.private_list(h)["words"], ["falcon"])
                with mock.patch.object(sbmeshare, "private_set", lambda *a, **k: None):          # not on at the end: said, not hidden
                    sbmeshare.merge_private(self.home, [{"kind": "words", "what": "falcon", "on": False, "at": time.time() + 9e6}])
                    with self.assertRaisesRegex(SystemExit, "NOT marked private"):
                        mod.cmd_me_private(a)

    def test_connected_tools_have_no_name(self):
        self.add("s1", ["I'll ask mcp__acme-bank-crm__find_customer now"], tools=[("ls", "")])
        for n, name in enumerate(("mcp__acme-bank-crm__find_customer", "acme.lookup", "Read", None), 200):
            self.con.execute("INSERT INTO tool_calls(sid,seq,ts,name,input,output,is_error) VALUES('birchbox:claude:s1',?,1,?,'','',0)", (n, name))
        self.con.execute("UPDATE sessions SET agent='acmeagent', model='acme-tuned-1' WHERE session='s1'")
        _, text, seen = self.share()
        self.assertNotIn("acme", (text + seen).lower())
        self.assertEqual([x["tool"] for x in json.loads(text)["steps"] if "tool" in x], ["Bash", "connected tool", "connected tool", "Read", "connected tool"])

    def test_the_list_is_complete_rarest_first(self):
        self.add("s1", ["Hello. We met Person Number" + chr(65 + i // 26) + chr(97 + i % 26) + ", ok" for i in range(90)] * 2 + ["then Zuzanna called, and Acme Bank too. Alice and Bo agreed on falconry-crm"],
                 cwd="/home/ada/falconry-crm")
        self.people_too = mock.patch.object(sbmeshare.pwd, "getpwall", return_value=[P("alice", "Bo Li", "/home/alice")])
        with self.people_too:
            r, _, seen = self.share()
        first = r["look_at"][:8]
        for n in ("Zuzanna", "Acme Bank"):
            self.assertIn(n, first)
        for n in ("alice", "Bo", "falconry-crm"):                              # known, but too ordinary or too short to take out
            self.assertIn(n, r["look_at"])
        self.assertGreater(len(r["look_at"]), 90)
        self.assertNotIn("Hello", r["look_at"])
        opening = seen[:seen.index("=" * 78)]
        for n in (*r["look_at"], "about", "page", "minute", "can't take it back", "Some are always missed"):
            self.assertIn(n, opening)

    def test_quoted_material_stays_out(self):
        table = "| name | due | note |\n|---|---|---|\n| marta | 1,240 EUR | diabetes |"
        quotes = [f"Here it is:\n{table}\nDone.", "```json\n{\"who\": \"marta\"}\n```\nDone.", "<pasted_content id=1>\nmarta\n</pasted_content>\nDone.", "> marta wrote\nDone.",
                  "log:\n    marta logged in\n    marta left\nDone.", "{\n\"who\": \"marta\"\n}\nDone.", "```\nmarta, never closed", "Here it is: ```\nmarta\n```\nDone.", "- ```csv\nmarta,1240\n```\nDone."]
        for q in quotes:
            self.assertNotIn("marta", sbmeshare.unquote(q), q)
            self.assertIn("left out", sbmeshare.unquote(q))
        plain = "- one\n- two\n    - three\n1. four\nuse `box me` or a | b"
        self.assertEqual(sbmeshare.unquote(plain), plain)
        self.add("s1", quotes)
        r, text, seen = self.share()
        self.assertNotIn("marta", text + seen)
        self.assertEqual(text.count("Done."), 8)
        self.assertEqual(r["quotes_left_out"], 9)
        self.assertIn("Here it is: [left out: 3 lines", text)
        self.assertIn("marta", self.share(quotes=True)[1])

    def test_one_file_per_chat(self):
        self.add("s1", ["Ada here"])
        self.add("s2", ["Bobby here"])
        r, text, _ = self.share()
        self.assertEqual(r["files"], ["chat-1.draft.jsonl", "chat-2.draft.jsonl"])
        self.assertEqual(text.count("[removed:person:1]"), 2)                 # each file counts for itself
        r, text, _ = self.share(one_file=True)
        self.assertEqual((r["files"], "[removed:person:2]" in text), (["chats.draft.jsonl"], True))

    def test_other_spellings(self):
        sbmeshare.private_set(self.home, "words", "José Núñez")
        ways = ["Jose Nunez", "Jose\u0301 Nu\u0301n\u0303ez", "Jos&eacute; N&uacute;&ntilde;ez", "Qu**im**by", "Qui\u200bmby", "\uff31uimby"]
        self.add("s1", ways)
        _, text, seen = self.share()
        for gone in ("jos", "nez", "imby", "Qui"):
            self.assertNotIn(gone, text + seen)
        for w in ways:                                                          # and the second look finds them without the first
            self.con.execute("DELETE FROM messages")
            self.con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES('birchbox:claude:s1',1,1,'user',?)", (w,))
            if "&" not in w:
                with self.subTest(w), mock.patch.object(sbmeshare.Scrub, "__call__", lambda self, t: t), self.assertRaises(RuntimeError):
                    self.share()

    def test_no_runaway(self):
        known = {"person": {"quimby"}, "machine": {"birchbox"}, "repository": set(), "domain": set()}
        scrub = sbmeshare.Scrub(sbme.hider(self.home), known, ["falcon"])
        for t in ("a" * 100000, "a." * 50000, "a-" * 50000, "a@" * 50000, "1 " * 50000, "| " * 50000, "/home/" * 20000, "Aa " * 30000, "`" * 50000, "&amp" * 20000):
            t0 = time.time()
            scrub(sbmeshare.unquote(t))
            sbmeshare.look_at([t], set())
            self.assertLess(time.time() - t0, 10, t[:8])

    def test_marks_with_a_clock_ahead_and_at_the_same_moment(self):
        import threading
        sbmeshare.merge_private(self.home, [{"kind": "words", "what": "falcon", "on": False, "at": time.time() + 86400}])
        sbmeshare.private_set(self.home, "words", "falcon")
        self.assertEqual(sbmeshare.private_list(self.home)["words"], ["falcon"])
        ts = [threading.Thread(target=sbmeshare.private_set, args=(self.home, "words", f"w{i}")) for i in range(20)]
        [t.start() for t in ts], [t.join() for t in ts]
        self.assertEqual(len(sbmeshare.private_list(self.home)["words"]), 21)
        for bad in ({}, "x", None, [1, 2], [{"kind": "words"}]):                                             # not "nothing is marked there"
            with self.assertRaises(ValueError):
                sbmeshare.merge_private(self.home, bad)

    def test_pick(self):
        self.add("s1", ["a pelican"])
        self.add("s2", ["a heron"], cwd="/home/ada/other")
        for how, want in (({"projects": ["shop"]}, ["s1"]), ({"words": "pelican"}, ["s1"]), ({"days": 1}, ["s1", "s2"])):
            self.assertEqual(sorted(r["session"] for r in sbmeshare.pick(self.con, **how)), want)
        with self.assertRaises(ValueError):
            sbmeshare.by_id(self.con, ["s1", "s9"])


if __name__ == "__main__":
    unittest.main()
