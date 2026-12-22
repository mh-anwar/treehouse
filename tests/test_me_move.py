"""Tests for lib/sbmemove.py (`box me move`). Temp homes play the machines, with real rsync, Git and SQLite.
    python3 -m unittest tests.test_me_move -v"""

import hashlib
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbme  # noqa: E402
import sbmemove as M  # noqa: E402

GIT = ["git", "-c", "user.name=a", "-c", "user.email=a@example.net", "-c", "init.defaultBranch=main"]


class PowerCut(BaseException):
    """Nothing after this runs."""


class Box:
    def __init__(self, tmp, name, main):
        self.name, self.main, self.accounts, self.up = name, main, ["alice"], True
        self.home = os.path.join(tmp, name)
        self.me = os.path.join(self.home, "me")
        os.mkdir(self.home)
        sbme.ingest(self.home, name)

    def who(self):
        return {"main": self.main, "account": self.accounts[0], "accounts": self.accounts}

    def put(self, rel, text="x"):
        p = os.path.join(self.me, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        return p

    def move(self, *others, **kw):
        return M.move(self.home, self.name, self.who(), [Peer(b) for b in others], say=lambda t: None, **kw)

    def compare(self, *others, **kw):
        return M.compare(self.home, self.who(), [Peer(b) for b in others], **kw)


class Peer:
    """Another home here instead of another machine. cut: the power goes before (n) or after (n + .5) step n."""
    cut, step, during, run = None, 0, None, ()

    def __init__(self, box):
        self.box, self.name = box, box.name

    def _step(self, fn):
        n, Peer.step = Peer.step, Peer.step + 1
        if Peer.cut == n:
            raise PowerCut
        out = fn()
        if Peer.cut == n + .5:
            raise PowerCut
        return out

    def call(self, *args, timeout=60):
        return self._step(lambda: M.answer(self.box.home, self.box.who(), *args)) if self.box.up else None

    def send(self, src, paths, folder):
        def go():
            why = M.copy(src, paths, os.path.join(self.box.me, folder) + "/", run=Peer.run)
            if Peer.during:
                Peer.during()
            return why
        return self._step(go)


def snap(top):
    """Everything about every file under `top` (reading may change only access times)."""
    out = {}
    for d, dirs, files in os.walk(top):
        for n in dirs + files:
            p = os.path.join(d, n)
            st = os.lstat(p)
            data = os.readlink(p) if os.path.islink(p) else ""
            if not data and os.path.isfile(p):
                with open(p, "rb") as f:
                    data = hashlib.sha256(f.read()).hexdigest()
            out[os.path.relpath(p, top)] = (st.st_mode, st.st_ino, 0 if os.path.isdir(p) else st.st_mtime_ns, data)
    return out


def rows(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT v FROM t ORDER BY rowid").fetchall()
    finally:
        con.close()


@unittest.skipUnless(shutil.which("rsync"), "needs rsync")
class Move(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.old, self.new = Box(self.tmp, "birchbox", False), Box(self.tmp, "oakbox", True)
        Peer.cut, Peer.step, Peer.during, Peer.run = None, 0, None, ()
        p = mock.patch.object(M, "SPARE", 0)
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        for d, _, _ in os.walk(self.tmp):
            os.chmod(d, 0o700)
        shutil.rmtree(self.tmp)

    def arrived(self, box=None):
        me = (box or self.new).me
        return sorted(n for n in os.listdir(me) if n.startswith("from-"))

    def refused(self, *words, fn=None, there=(), **kw):
        """It stops, says why, and nothing on either side is different (but for new folders `there`)."""
        a, b = snap(self.old.me), snap(self.new.me)
        with self.assertRaises(M.Stop) as e:
            (fn or self.old.move)(self.new, **kw)
        for w in words:
            self.assertIn(w, str(e.exception))
        self.assertEqual(snap(self.old.me), a)
        now = snap(self.new.me)
        self.assertEqual({k: v for k, v in now.items() if k in b}, b)
        self.assertEqual(sorted(k for k in now if k not in b and "/" not in k), sorted(there))
        return str(e.exception)

    def moved(self, box=None, to=None, **kw):
        """A move that works: originals and what was there are untouched. The new folder."""
        box, to = box or self.old, to or self.new
        a, b, had = snap(box.me), snap(to.me), self.arrived(to)
        box.move(to, **kw)
        now = snap(box.me)
        self.assertEqual([n for n in now if n not in a and not M.NOTE.fullmatch(n)], [])
        self.assertEqual({k: v for k, v in now.items() if k in a}, a)
        now = snap(to.me)
        self.assertEqual({k: v for k, v in now.items() if k in b}, b)
        new = [n for n in self.arrived(to) if n not in had]
        self.assertEqual((len(new), new[0].endswith(M.UNFINISHED)), (1, False))
        return os.path.join(to.me, new[0])

    # ---------- what arrives ----------

    def test_everything_of_the_person_and_only_that(self):
        long = "n" * 246 + ".txt"
        for n in ("goals.md", "#not a comment", ";nor this", "-rf", "a\nb \\ é", "agents.db.notes.md", "raw/holiday.cr2", long,
                  "empty/x", os.fsdecode(b"\xff\xfe")):
            self.old.put(n, n if n.isascii() else "odd")
            if n != "empty/x":
                self.new.put(n, "main's own")
        os.unlink(os.path.join(self.old.me, "empty/x"))
        self.old.put("raw/claude/s.jsonl.xz")
        os.symlink("goals.md", os.path.join(self.old.me, "link"))
        os.link(os.path.join(self.old.me, "goals.md"), os.path.join(self.old.me, "same"))
        self.old.put("locked/old", "old")
        os.chmod(os.path.join(self.old.me, "locked"), 0o500)
        os.mkdir(os.path.join(self.old.me, "from-x-2026-01-02.unfinished"))
        got = self.moved()
        want = {k: (v[0], v[3]) for k, v in snap(self.old.me).items()
                if not k.startswith(("agents.db", "raw/claude", ".", "AGENTS", "CLAUDE", "queries", "COPIED", "from-"))
                or k == "agents.db.notes.md"}
        self.assertEqual({k: (v[0], v[3]) for k, v in snap(got).items()}, want)
        self.assertIn(long, want)
        self.assertEqual(os.stat(got).st_mode & 0o777, 0o700)
        self.refused("before", "--again")
        self.assertNotEqual(self.moved(again=True), got)

    def test_nothing_of_the_persons_own(self):
        for n in (".never-shared.json", ".never-shared.json.lock", "sessions-to-share/sessions-1/chat-1.draft.jsonl"):       # `box me share`
            self.old.put(n)
        self.assertIn("nothing of your own", self.old.move(self.new))
        self.assertEqual(self.arrived(), [])

    def db(self, box, row, wal=True):
        """A database whose program was killed: rows still in its -wal."""
        p = os.path.join(box.me, "notes.db")
        subprocess.run([sys.executable, "-c", "import os,sqlite3,sys\nc=sqlite3.connect(sys.argv[1])\n"
                        "c.execute('PRAGMA journal_mode=wal')\nc.execute('CREATE TABLE t(v)')\nc.commit()\n"
                        "c.execute('PRAGMA wal_checkpoint(TRUNCATE)')\nc.execute('INSERT INTO t VALUES(?)',(sys.argv[2],))\n"
                        "c.commit()\nos._exit(0) if sys.argv[3] else c.close()", p, row, "1" if wal else ""], check=True)
        self.assertEqual(os.path.exists(p + "-wal"), wal)
        return p

    def test_databases_with_a_leftover_wal(self):
        for wal in (True, False):
            with self.subTest(main_has_wal=wal):
                for b in (self.old, self.new):
                    for x in ("", "-wal", "-shm"):
                        if os.path.exists(os.path.join(b.me, "notes.db" + x)):
                            os.unlink(os.path.join(b.me, "notes.db" + x))
                self.db(self.old, "OTHER")
                p = self.db(self.new, "MAIN", wal)
                got = self.moved(again=True)
                self.assertEqual((rows(os.path.join(got, "notes.db")), rows(p)), ([("OTHER",)], [("MAIN",)]))

    def test_git_repositories_on_both(self):
        def git(d, *a):
            return subprocess.run([*GIT, "-C", d, *a], check=True, capture_output=True, text=True).stdout.strip()
        heads = {}
        for b in (self.old, self.new):
            b.put("plan.md", b.name)
            git(b.me, "init", "-q")
            git(b.me, "add", "plan.md", "AGENTS.md")
            git(b.me, "commit", "-qm", b.name)
            git(b.me, "clone", "-q", "--bare", ".", "r.git")
            git(b.me, "pack-refs", "--all")
            heads[b.name] = git(b.me, "rev-parse", "main")
        got = self.moved()
        for d, name in ((self.new.me, "oakbox"), (got, "birchbox")):
            for r in (d, os.path.join(d, "r.git")):
                self.assertEqual(git(r, "rev-parse", "main"), heads[name])
                self.assertNotIn("dangling", git(r, "fsck", "--full"))
        self.assertEqual(git(got, "status", "--porcelain", "-uno"), "")

    # ---------- what stops it ----------

    def test_a_writer_with_an_open_file(self):
        p = self.old.put("log.txt")
        w = subprocess.Popen([sys.executable, "-c", "import sys;f=open(sys.argv[1],'a');print(1,flush=True);sys.stdin.read()", p],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd="/")
        try:
            w.stdout.readline()
            self.refused("open for writing", "log.txt")
            self.refused("open for writing", fn=self.old.move, check=True)
        finally:
            w.communicate()
        with open(p):                      # only read: no reason to wait
            self.moved()

    def test_written_to_during_the_copy(self):
        self.old.put("a.txt")
        for what in (lambda: self.old.put("a.txt", "y"), lambda: self.old.put("late.txt")):
            with self.subTest(), self.assertRaises(M.Stop) as e:
                Peer.during = what
                self.old.move(self.new)
            self.assertIn("changed during the copy", str(e.exception))
        Peer.during = lambda: self.new.put(next(n for n in self.arrived() if "-3." in n) + "/a.txt", "broken")
        with self.assertRaises(M.Stop) as e:
            self.old.move(self.new)
        self.assertIn("isn't the same", str(e.exception))
        self.assertEqual([n for n in self.arrived() if not n.endswith(M.UNFINISHED)], [])
        self.assertEqual(M.notes(self.old.me, "oakbox"), [])

    def test_links(self):
        self.old.put("a.txt")
        me = os.path.join(self.old.me, "")
        os.symlink("/etc/hostname", me + "out")
        self.refused("out -> /etc/hostname", "--links")
        self.old.put("wt/.git", "gitdir: /srv/repo/.git/worktrees/wt")
        self.refused("wt/.git -> /srv/repo")
        self.assertEqual(os.readlink(os.path.join(self.moved(links=True), "out")), "/etc/hostname")

    def test_me_is_a_link(self):
        self.old.put("a.txt")
        for b in (self.old, self.new):
            os.rename(b.me, b.me + "2")
            os.symlink("me2", b.me)
            self.refused("link to another folder")
            os.unlink(b.me)
            os.rename(b.me + "2", b.me)

    def test_what_cant_be_copied(self):
        p = self.old.put("a.txt")
        if os.getuid():
            os.chmod(p, 0)
            with self.assertRaises(M.Stop) as e:
                self.old.move(self.new)
            self.assertIn("a.txt: can't be read", str(e.exception))
            self.assertEqual((os.stat(p).st_mode & 0o777, self.arrived()), (0, []))
            os.chmod(p, 0o600)
        s = socket.socket(socket.AF_UNIX)
        self.addCleanup(s.close)
        cwd = os.getcwd()
        os.chdir(self.old.me)
        try:
            s.bind("sock")
        finally:
            os.chdir(cwd)
        self.refused("sock: a pipe, socket or device")

    def test_a_full_disk(self):
        self.old.put("big", "x" * 3_000_000)
        with mock.patch.object(M, "SPARE", 1 << 60):
            self.refused("too little free disk")
        # a disk of 1 MB below the new folder, for this one rsync; else a limit on what it may write
        mount = 'exec 3<&0; mount -t tmpfs -o size=1m none "$0" && exec "$@" <&3'
        real, ns = M.copy, not subprocess.run(["unshare", "-rm", "true"], capture_output=True).returncode

        def full(src, paths, dst, run=()):
            return real(src, paths, dst, run=["unshare", "-rm", "sh", "-c", mount, dst] if ns else ["prlimit", "--fsize=1000000"])
        with mock.patch.object(M, "copy", full):
            day = time.strftime("%Y-%m-%d")
            said = self.refused("The copy stopped", "as they were", there=[f"from-birchbox-{day}{M.UNFINISHED}"])
        if ns:
            self.assertIn("No space left", said)
        self.moved()

    def test_which_machine_and_whose(self):
        self.old.put("a.txt")
        self.new.up = False
        self.refused("No main machine answers", "oakbox")
        self.new.up, third = True, Box(self.tmp, "elmbox", True)
        with self.assertRaises(M.Stop) as e:
            self.old.move(self.new, third)
        self.assertIn("elmbox", str(e.exception))
        self.refused("This is the main machine", fn=lambda o: o.move(self.old))
        self.new.accounts = ["alice", "ada"]
        self.refused("--account", "ada", "alice")
        self.refused("answers as alice", account="ada")
        self.new.accounts = ["ada"]
        self.refused("--account")
        self.moved(account="ada")

    # ---------- interruptions ----------

    def test_a_power_cut_at_each_step(self):
        self.old.put("a.txt", "A")
        self.new.put("a.txt", "B")
        a, b = snap(self.old.me), snap(self.new.me)
        steps = ("where", "begin", "send", "read", "finish")
        for cut in [n + h for n in range(len(steps)) for h in (0, .5)]:
            with self.subTest(step=steps[int(cut)], after=cut % 1 > 0):
                Peer.cut, Peer.step = cut, 0
                with self.assertRaises(PowerCut):
                    self.old.move(self.new)
                self.assertEqual(snap(self.old.me), a)
                now = snap(self.new.me)
                self.assertEqual({k: v for k, v in now.items() if k in b}, b)
                self.assertEqual([n for n in self.arrived() if not n.endswith(M.UNFINISHED)] != [], cut == 4.5)
        Peer.cut = None
        self.moved()

    def test_on_disk_before_it_counts_as_done(self):
        self.old.put("d/a.txt")
        log, fsync, rename = [], os.fsync, os.rename
        with (mock.patch.object(os, "fsync", lambda fd: (log.append(os.readlink(f"/proc/self/fd/{fd}")), fsync(fd))),
              mock.patch.object(os, "rename", lambda a, b: (log.append("rename"), rename(a, b)))):
            got = self.moved()
        half, at = got + M.UNFINISHED, log.index("rename")
        self.assertEqual({half, half + "/d", half + "/d/a.txt"} - set(log[:at]), set())
        self.assertIn(self.new.me, log[at:])
        self.assertTrue(log[-1] == self.old.me and "COPIED-TO-oakbox" in log[-2])

    def test_the_role_flips_back(self):
        self.old.put("a.txt", "A")
        first = self.moved()
        self.old.main, self.new.main = True, False
        self.new.put("b.txt", "B")
        got = self.moved(self.new, self.old)               # what came from there goes along: it may have changed since
        with open(os.path.join(got, os.path.basename(first), "a.txt")) as f:
            self.assertEqual(f.read(), "A")
        self.assertTrue(os.path.exists(os.path.join(self.old.me, "a.txt")))

    def test_a_clock_at_1970(self):
        self.old.put("a.txt")
        with mock.patch.object(M.time, "strftime", lambda f: "1970-01-01"):
            got = self.moved()
            self.assertEqual(os.path.basename(got), "from-birchbox-1970-01-01")
            self.assertEqual(os.path.basename(self.moved(again=True)), "from-birchbox-1970-01-01-2")
        for b in (self.old, self.new):                     # nothing that runs by itself touches either
            sbme.ingest(b.home, b.name)
        self.assertTrue(os.path.exists(os.path.join(got, "a.txt")) and os.path.exists(os.path.join(self.old.me, "a.txt")))

    # ---------- comparing again ----------

    def test_compare(self):
        self.old.put("d/a.txt", "A")
        self.old.put("b.txt", "B")
        self.refused("no note", fn=self.old.compare)
        got = self.moved()
        a, b = snap(self.old.me), snap(self.new.me)
        self.assertIn("All the same right now: 2 files", self.old.compare(self.new))
        self.assertEqual((snap(self.old.me), snap(self.new.me)), (a, b))
        self.old.put("b.txt", "C")
        self.old.put("new.txt")
        os.unlink(os.path.join(self.old.me, "d/a.txt"))
        said = self.refused("b.txt: different", "new.txt: only here", "d/a.txt: only on oakbox", fn=self.old.compare)
        self.assertEqual(len(said.splitlines()), 4)
        os.rename(got, got + "x")
        self.refused("any more", fn=self.old.compare)

    def test_mounts(self):
        """Read from the kernel's own list, in a namespace of its own where there may be one."""
        p = os.path.join(self.tmp, "mountinfo")
        me = os.path.realpath(self.old.me)
        with open(p, "w") as f:
            for at in ("/", me, me + "2/x", me + r"/my\040disk", me + "/raw/claude"):
                f.write(f"36 35 98:0 /r {at} rw,noatime master:1 - ext4 /dev/root rw\n")
        self.assertEqual(M.mounts(self.old.me, p), ["my disk", "raw/claude"])
        self.old.put("my disk/a.txt")
        real = M.mounts
        with mock.patch.object(M, "mounts", lambda top: real(top, p)):
            self.refused("mounted", "my disk")
            self.refused("mounted", check=True)
        self.moved()
        if subprocess.run(["unshare", "-rm", "true"], capture_output=True).returncode == 0:
            out = subprocess.run(["unshare", "-rm", "sh", "-c", 'mount --bind "$1" "$2/my disk" && exec "$3" -c '
                                  '"import sys; sys.path.insert(0, sys.argv[1]); import sbmemove; sbmemove.survey(sys.argv[2])" "$4" "$2"',
                                  "sh", self.new.me, me, sys.executable, os.path.dirname(M.__file__)], capture_output=True, text=True)
            self.assertIn("mounted", out.stderr)

    def test_a_repository_whose_files_are_elsewhere(self):
        subprocess.run([*GIT, "init", "-q", os.path.join(self.old.me, "repo")], check=True)
        for to, stops in ((os.path.join(self.old.me, "repo"), True), ("../../../else", True), ("..", False)):
            subprocess.run([*GIT, "config", "--file", os.path.join(self.old.me, "repo/.git/config"), "core.worktree", to], check=True)
            with self.subTest(to):
                if stops:
                    self.refused("repo/.git/config -> " + to, "--links")
                else:
                    self.moved()

    def test_over_ssh(self):
        """The real Peer, with an `ssh` that runs the command in the other home, and a `box` that answers there."""
        bin = os.path.join(self.tmp, "bin")
        os.mkdir(bin)
        lib = os.path.dirname(M.__file__)
        for name, text in (
                ("ssh", f"""#!/bin/sh
echo "$@" >> {bin}/log
while [ "$1" != oakbox ]; do shift; done
shift; cd {self.new.home} && exec sh -c "$*"
"""),
                ("box", f"""#!{sys.executable}
import json, sys
sys.path.insert(0, {lib!r})
import sbmemove
assert sys.argv[1] == "_me-move"
who = {{"main": True, "account": "ada", "accounts": ["ada"]}}
print(json.dumps(sbmemove.answer({self.new.home!r}, who, *sys.argv[2:])))
""")):
            with open(os.path.join(bin, name), "w") as f:
                f.write(text)
            os.chmod(os.path.join(bin, name), 0o755)
        odd = os.fsdecode(b"it's \xff")
        self.old.put("d/" + odd, "A")
        with mock.patch.dict(os.environ, PATH=bin + ":" + os.environ["PATH"]):
            args = (self.old.home, "birchbox", self.old.who(), [M.Peer("oakbox", "oakbox", ["-o", "BatchMode=yes"], "ada")])
            said = M.move(*args, account="ada", say=lambda t: None)
            self.assertIn("Copied and compared", said)
            self.assertIn("All the same", M.compare(args[0], args[2], args[3], account="ada"))
            self.assertIsNone(M.Peer("oakbox", "oakbox").call("no-such", "a", "b", "c"))
        with open(os.path.join(self.new.me, self.arrived()[0], "d", odd)) as f:
            self.assertEqual(f.read(), "A")
        with open(os.path.join(bin, "log")) as f:
            self.assertTrue(all("-l ada" in x for x in f.read().splitlines()[:-1]))

    def test_answers_only_about_its_own_folders(self):
        for op in ("read", "finish"):
            for arg in ("", "..", "raw", "../me", "from-x", "from-a-2026-01-01/../.."):
                self.assertEqual(M.answer(self.new.home, self.new.who(), op, arg), {"ok": False})
        self.assertEqual(M.answer(self.new.home, self.new.who(), "begin", "../x"), {"ok": False})


if __name__ == "__main__":
    unittest.main()
