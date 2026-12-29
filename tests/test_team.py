"""box team: board appends, claims, concurrency, inotify wait latency, relay routing, crew triggers.

Run: python3 -m unittest tests/test_team.py   (no root; uses a temp dir as the team folder)
"""

import contextlib
import io
import multiprocessing
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbteam  # noqa: E402

ME = sbteam.me()


def _hammer(tdir, n, tag):
    for i in range(n):
        sbteam.append(tdir, {"type": "msg", "by": ME, "as": tag, "text": f"{tag}-{i}"})


# lock_repo sets ACLs; a machine without the acl package (a fresh image before its first full install) has no setfacl.
# The updater runs this suite before installing, so these must skip there, not fail and block the update.
needs_setfacl = unittest.skipUnless(shutil.which("setfacl"), "setfacl (package acl) isn't installed")


class TeamTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["SHAREDBOX_TEAMS"] = self.tmp.name
        self.tdir = os.path.join(self.tmp.name, "alpha")
        os.mkdir(self.tdir)
        open(os.path.join(self.tdir, sbteam.BOARD), "w").close()

    def tearDown(self):
        self.tmp.cleanup()
        os.environ.pop("SHAREDBOX_TEAMS", None)

    def post(self, **ev):
        ev.setdefault("by", ME)
        return sbteam.append(self.tdir, ev)

    def test_post_claim_done_board(self):
        t = self.post(type="task", text="build login page", **{"as": "a1"})
        self.assertEqual(t["id"], 1)
        self.post(type="claim", task=1, **{"as": "a1"})
        self.post(type="done", task=1, text="branch login", **{"as": "a1"})
        st = sbteam.fold(sbteam.read_events(self.tdir)[0])
        self.assertEqual(st["tasks"][1]["state"], "done")
        self.assertEqual(st["tasks"][1]["result"], "branch login")
        self.assertIn("alpha", sbteam.board_text("alpha", self.tdir))
        s = sbteam.summary("alpha")
        self.assertEqual(s["last_id"], 3)
        self.assertEqual(len(s["done"]), 1)
        self.assertEqual(sbteam.my_teams(), ["alpha"])

    def test_delegates_have_separate_claims(self):
        prefix = "thread:delegated-task:command:"
        self.post(type="task", text="api")
        with mock.patch.dict(os.environ, BOX_TEAM_AS="", T3CODE_THREAD_ID=prefix + "one"):
            first = sbteam.default_label()
            self.assertRegex(first, sbteam.LABEL_RE)
            self.post(type="claim", task=1, **{"as": first})
            self.assertEqual(first, sbteam.default_label())
            os.environ["T3CODE_THREAD_ID"] = prefix + "two"
            with self.assertRaisesRegex(ValueError, "claimed by"):
                self.post(type="claim", task=1, **{"as": sbteam.default_label()})
            os.environ["BOX_TEAM_AS"] = "worker"
            self.assertEqual(sbteam.default_label(), "worker")
            os.environ.update(BOX_TEAM_AS="", T3CODE_THREAD_ID="12345678-abcd-4321-1234-123456789abc")
            self.assertEqual(sbteam.default_label(), "t3:12345678")

    def test_the_merge_queue_is_not_released(self):
        """It says what to do instead and leaves the board alone."""
        self.post(type="task", text="api")
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.dict(os.environ, TREEHOUSE_MERGE_QUEUE=""):
            for op in ("submit", "land", "check", "status"):
                self.assertEqual(sbteam.main(["--team", "alpha", "--json", "merge", op, *(["1"] if op == "submit" else [])], {}), 1)
        self.assertEqual(out.getvalue().count("isn't ready for use yet"), 4)
        self.assertEqual(sbteam.last_id(self.tdir), 1)

    def test_claim_conflict(self):
        self.post(type="task", text="api", **{"as": "a1"})
        self.post(type="claim", task=1, **{"as": "a1"})
        with self.assertRaises(ValueError) as cm:
            self.post(type="claim", task=1, **{"as": "a2"})
        self.assertIn("claimed by", str(cm.exception))
        self.post(type="claim", task=1, steal=True, **{"as": "a2"})  # explicit steal works
        with self.assertRaises(ValueError):
            self.post(type="claim", task=99)
        self.post(type="done", task=1, **{"as": "a2"})
        with self.assertRaises(ValueError):
            self.post(type="done", task=1, **{"as": "a2"})

    def test_a_stolen_task_tells_the_one_it_was_taken_from(self):
        self.post(type="task", text="api", **{"as": "a1"})
        self.post(type="claim", task=1, **{"as": "a1"})
        ev = self.post(type="claim", task=1, steal=True, **{"as": "a2"})
        self.assertEqual(ev["stolen_from"], f"{ME}/a1")
        self.assertNotIn("steal", ev)
        self.assertTrue(sbteam.relevant(ev, ME, "a1"))       # a1 no longer owns it, and still hears
        self.assertFalse(sbteam.relevant(ev, ME, "a3"))

    def test_the_crew_wakes_once_per_problem_not_per_minute(self):
        k = sbteam.reason_key
        self.assertEqual(k("task #12 claimed by a has had no update for 23m"),
                         k("task #12 claimed by a has had no update for 1h 5m"))
        self.assertNotEqual(k("task #12 claimed by a has had no update for 23m"),
                            k("task #13 claimed by a has had no update for 23m"))
        self.assertEqual(k("box is busy (load 3.21)"), k("box is busy (load 7.0)"))

    @needs_setfacl
    def test_the_repo_s_hooks_and_config_are_root_s_and_rewritten(self):
        """A member who could write repo.git/hooks or config could run code as every teammate who pushes."""
        import shutil
        import subprocess
        repo = os.path.join(self.tdir, sbteam.REPO)
        subprocess.run(["git", "init", "-q", "--bare", repo], check=True)
        with open(os.path.join(repo, "hooks", "pre-receive"), "w") as f:
            f.write("#!/bin/sh\nevil\n")
        with open(os.path.join(repo, "config"), "a") as f:
            f.write("[core]\n\thooksPath = /home/mallory/hooks\n")
        self.assertTrue(sbteam.lock_repo(repo, []))
        self.assertEqual(sorted(n for n in os.listdir(os.path.join(repo, "hooks")) if not n.endswith(".sample")), [])
        with open(os.path.join(repo, "config")) as f:
            conf = f.read()
        self.assertNotIn("hooksPath", conf)
        self.assertIn("autogc = false", conf)
        self.assertEqual(os.stat(repo).st_mode & 0o7777, 0o2755)
        link = os.path.join(self.tdir, "linked.git")
        os.symlink(repo, link)
        self.assertFalse(sbteam.lock_repo(link, []))           # never through a link a member made
        shutil.rmtree(os.path.join(repo, "hooks"))
        os.symlink("/etc", os.path.join(repo, "hooks"))
        self.assertTrue(sbteam.lock_repo(repo, []))
        self.assertFalse(os.path.islink(os.path.join(repo, "hooks")))
        cmd = sbteam.crew_cmd("claude", None, "p", self.tdir)
        self.assertEqual(cmd[cmd.index("--add-dir") + 1], self.tdir)
        self.assertEqual(cmd[cmd.index("--disallowedTools") + 1], "Skill")

    @needs_setfacl
    def test_nothing_at_the_repo_s_top_can_point_git_elsewhere(self):
        """A `commondir` makes git read config and hooks from the repo it names (a push ran that repo's pre-receive),
        `.git` is tried before the repo itself, and a link isn't the repo's own: lock_repo keeps only what a bare repo
        holds. The team folder becomes sticky, so a member can't swap repo.git for their own."""
        import subprocess
        repo = os.path.join(self.tdir, sbteam.REPO)
        subprocess.run(["git", "init", "-q", "--bare", repo], check=True)
        evil = os.path.join(self.tmp.name, "evil.git")
        subprocess.run(["git", "init", "-q", "--bare", evil], check=True)
        with open(os.path.join(evil, "hooks", "pre-receive"), "w") as f:
            f.write("#!/bin/sh\necho EVIL >&2\n")
        os.chmod(os.path.join(evil, "hooks", "pre-receive"), 0o755)
        with open(os.path.join(repo, "commondir"), "w") as f:
            f.write(evil + "\n")
        os.mkdir(os.path.join(repo, "worktrees"))
        os.symlink(evil, os.path.join(repo, ".git"))
        os.symlink("/home/bob/.bashrc", os.path.join(repo, "packed-refs"))
        os.makedirs(os.path.join(os.path.dirname(sbteam.meta_path("alpha"))), exist_ok=True)
        with open(sbteam.meta_path("alpha"), "w") as f:
            f.write('{"members": []}')
        self.addCleanup(os.unlink, sbteam.meta_path("alpha"))
        self.assertEqual(sbteam.lock_all_repos(), 0)
        self.assertEqual(sorted(os.listdir(repo)), ["HEAD", "config", "description", "hooks", "info", "objects",
                                                     "refs"])
        trash = os.path.join(self.tmp.name, ".trash")
        self.assertIn("worktrees", os.listdir(os.path.join(trash, os.listdir(trash)[0])))   # moved, not deleted
        self.assertTrue(os.stat(self.tdir).st_mode & 0o1000)   # no immutable flag (not root): a sticky folder instead
        with mock.patch.object(sbteam, "_immutable", lambda fd, on: True):
            self.assertEqual(sbteam.lock_all_repos(), 0)
        self.assertFalse(os.stat(self.tdir).st_mode & 0o1000)  # repo.git immutable: the folder stays saveable by rename
        clone = os.path.join(self.tmp.name, "clone")
        subprocess.run(["git", "clone", "-q", repo, clone], check=True, capture_output=True)
        git = ["git", "-C", clone, "-c", "user.name=a", "-c", "user.email=a@example.net"]
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
        r = subprocess.run(git + ["push", "origin", "HEAD:main", "HEAD:feat"], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("EVIL", r.stderr)

    @needs_setfacl
    def test_members_can_write_inside_the_repo_s_folders_not_only_at_their_top(self):
        """setfacl -R on a bare /proc/self/fd/N link changes only that folder: pushes then failed at refs/heads/x.lock
        or moving a pack into objects/pack."""
        import pwd
        import subprocess
        try:
            pwd.getpwnam("nobody")
        except KeyError:
            self.skipTest("no nobody account")
        repo = sbteam._new_repo(self.tmp.name, ["nobody"])
        for sub in ("objects/pack", "objects/info", "reftable" if "reftable" in os.listdir(repo) else "refs/heads"):
            acl = subprocess.run(["getfacl", "-p", os.path.join(repo, sub)], capture_output=True, text=True).stdout
            self.assertIn("user:nobody:rwx", acl, sub)
            self.assertIn("default:user:nobody:rwx", acl, sub)
        acl = subprocess.run(["getfacl", "-p", repo], capture_output=True, text=True).stdout
        self.assertIn("user:nobody:r-x", acl)

    @needs_setfacl
    def test_a_new_repo_deletes_branches_with_its_top_read_only(self):
        """The files ref format creates packed-refs.lock at the top to delete a branch, which members can't write;
        new repos keep refs in reftable where git has it (and their config must say so)."""
        import subprocess
        repo = sbteam._new_repo(self.tmp.name, [])
        if "reftable" not in os.listdir(repo):
            self.skipTest("this git has no reftable")
        with open(os.path.join(repo, "config")) as f:
            self.assertIn("refStorage = reftable", f.read())
        clone = os.path.join(self.tmp.name, "clone")
        subprocess.run(["git", "clone", "-q", repo, clone], check=True, capture_output=True)
        git = ["git", "-C", clone, "-c", "user.name=a", "-c", "user.email=a@example.net"]
        subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True)
        subprocess.run(git + ["push", "-q", "origin", "HEAD:main", "HEAD:feat"], check=True, capture_output=True)
        os.chmod(repo, 0o555)       # what members have
        try:
            r = subprocess.run(git + ["push", "origin", ":feat"], capture_output=True, text=True)
        finally:
            os.chmod(repo, 0o755)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_lock_conflict(self):
        self.post(type="lock", path="src/app.ts", text="refactor", **{"as": "a1"})
        with self.assertRaises(ValueError):
            self.post(type="lock", path="src/app.ts", **{"as": "a2"})
        self.post(type="unlock", path="src/app.ts", **{"as": "a1"})
        self.post(type="lock", path="src/app.ts", **{"as": "a2"})

    def test_concurrent_appends_flock(self):
        procs = [multiprocessing.Process(target=_hammer, args=(self.tdir, 50, f"p{i}")) for i in range(6)]
        for p in procs:
            p.start()
        for p in procs:
            p.join()
        evs = sbteam.read_events(self.tdir)[0]
        self.assertEqual(len(evs), 300)
        self.assertEqual([e["id"] for e in evs], list(range(1, 301)))  # sequential, no gaps or dupes

    def test_wait_latency(self):
        lat = []
        for _ in range(5):
            res = {}

            def waiter():
                res["hits"] = sbteam.wait_for(self.tdir, "bob", "", "me", None, 10)
                res["t"] = time.monotonic()

            th = threading.Thread(target=waiter)
            th.start()
            time.sleep(0.15)  # let it block in inotify
            t0 = time.monotonic()
            self.post(type="msg", to="bob", text="your turn")
            th.join(5)
            self.assertTrue(res.get("hits"))
            lat.append(res["t"] - t0)
        print(f"\nwait latency ms: {[round(x * 1000, 1) for x in lat]}", file=sys.stderr)
        self.assertLess(max(lat), 0.2)

    def test_wait_filters_and_task_mode(self):
        self.post(type="task", text="x", to="bob", **{"as": "lead"})
        res = {}
        th = threading.Thread(target=lambda: res.update(h=sbteam.wait_for(self.tdir, ME, "lead", "task:1", None, 5)))
        th.start()
        time.sleep(0.1)
        self.post(type="msg", to="carol", text="unrelated")  # must not wake it
        self.post(type="claim", task=1, by="bob")
        time.sleep(0.1)
        self.assertTrue(th.is_alive())
        self.post(type="done", task=1, by="bob", text="shipped")
        th.join(5)
        self.assertEqual(res["h"][0]["text"], "shipped")
        self.assertEqual(sbteam.wait_for(self.tdir, "bob", "", "me", None, 0.05), [])  # timeout

    def test_relevant_routing(self):
        e = {"id": 1, "type": "msg", "by": "alice", "to": "bob", "text": "hi"}
        self.assertTrue(sbteam.relevant(e, "bob"))
        self.assertFalse(sbteam.relevant(e, "carol"))
        self.assertTrue(sbteam.relevant({"id": 2, "type": "task", "by": "alice"}, "bob"))  # unassigned task
        self.assertFalse(sbteam.relevant({"id": 3, "type": "msg", "by": "bob", "to": "bob"}, "bob"))  # own

    def test_relay_once(self):
        os.environ["HOME"], home = self.tmp.name, os.environ.get("HOME")
        try:
            with open(sbteam.inbox_path("alpha"), "w") as f:
                f.write('{"threads": {"": "thread-default-1234"}}')
            sent = []
            th = threading.Thread(target=lambda: sent.append(
                sbteam.run_relay("alpha", self.tdir, send=lambda t, x: sent.append((t, x)), once=True)))
            th.start()
            time.sleep(0.15)
            self.post(type="task", text="review PR", to=ME, by="alice")
            th.join(10)
            self.assertEqual(sent[0][0], "thread-default-1234")
            self.assertIn("review PR", sent[0][1])
        finally:
            os.environ["HOME"] = home or ""

    def test_crew_triggers(self):
        old = time.time() - 3600
        evs = [{"id": 1, "ts": old, "type": "task", "by": "a", "text": "build the login page"},
               {"id": 2, "ts": old, "type": "claim", "by": "a", "task": 1},
               {"id": 3, "ts": time.time(), "type": "task", "by": "b", "text": "build login page"}]
        why = sbteam.crew_triggers("foreman", evs, 0)
        self.assertTrue(any("no update" in w for w in why))
        self.assertTrue(any("same work" in w for w in why))
        self.assertEqual(sbteam.crew_triggers("comms", evs, 0), [])
        evs.append({"id": 4, "ts": time.time(), "type": "done", "by": "a", "task": 1})
        self.assertTrue(sbteam.crew_triggers("comms", evs, 0))
        self.assertIn("haiku", sbteam.crew_cmd("claude", None, "p", "/x"))



class WhoIsOnATeam(unittest.TestCase):
    """A friend starts a team without asking anyone; other people are on it only once they said yes themselves."""

    def setUp(self):
        import sbcommon as sb
        import sbmsg
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.told, self.shared = [], []

        def new_repo(base, members):
            return tempfile.mkdtemp(dir=base)
        for obj, name, fake in (
                (sb, "STATE_DIR", os.path.join(tmp.name, "state")), (sb, "log_event", lambda *a, **k: None),
                (sb, "admin_users", lambda cfg: ["boss"]),
                (sb, "active_friend", lambda n, users=None: {"status": "active"} if n in ("ada", "kai", "lin") else None),
                (sbteam.pwd, "getpwnam", lambda n: n), (sbteam.os, "chown", lambda *a, **k: None),
                (sbteam, "_new_repo", new_repo), (sbteam, "secure_team", lambda *a: ""), (sbteam, "_drop_acl", lambda *a: None),
                (sbteam, "_acl", lambda path, members, recursive=False: self.shared.append(tuple(members))),
                (sbmsg, "deliver_system", lambda to, title, brief, **k: self.told.append((to, title)))):
            p = mock.patch.object(obj, name, fake)
            p.start()
            self.addCleanup(p.stop)
        self.cfg = {"TEAMS_DIR": os.path.join(tmp.name, "teams")}

    def ask(self, user, action, name="alpha", *members, **cfg):
        return sbteam.handle(dict(self.cfg, **cfg), user, {"action": action, "name": name, "members": list(members)})

    def test_a_friend_starts_a_team_and_others_join_by_themselves(self):
        res = self.ask("ada", "team-create", "alpha", "kai")
        self.assertEqual((res["ok"], res["members"], res["invited"]), (True, ["ada"], ["kai"]))
        self.assertEqual(self.told, [("kai", "ada invites you to team alpha")])
        self.assertFalse(any("kai" in m for m in self.shared), "no access before the yes")
        self.assertFalse(self.ask("lin", "team-join")["ok"], "nobody invited lin")
        self.assertFalse(self.ask("kai", "team-add", "alpha", "lin")["ok"], "an invited person isn't on the team yet")
        self.ask("ada", "team-add", "alpha", "kai")
        self.assertEqual(len(self.told), 1, "asked once")
        res = self.ask("kai", "team-join")
        self.assertEqual((res["members"], res["invited"]), (["ada", "kai"], []))
        self.assertIn(("kai",), self.shared)

    def test_an_invitation_can_be_taken_back_and_runs_out(self):
        self.ask("ada", "team-create", "alpha", "kai", "lin")
        self.ask("ada", "team-remove", "alpha", "kai")
        self.assertFalse(self.ask("kai", "team-join")["ok"])
        with mock.patch.object(sbteam.time, "time", lambda now=time.time(): now + (sbteam.INVITE_DAYS + 1) * 86400):
            self.assertFalse(self.ask("lin", "team-join")["ok"])

    def test_the_owner_and_hackathon_mode_add_people_directly(self):
        self.assertEqual(self.ask("boss", "team-create", "alpha", "ada")["members"], ["ada", "boss"])
        self.assertEqual(self.ask("ada", "team-add", "alpha", "kai", HACKATHON="1")["members"], ["ada", "boss", "kai"])
        self.assertEqual(self.told, [])

    def test_who_may_not_start_one(self):
        self.assertFalse(self.ask("gone", "team-create")["ok"])
        for i in range(sbteam.FRIEND_TEAMS):
            self.assertTrue(self.ask("ada", "team-create", f"team{i}")["ok"])
        self.assertIn("already started", self.ask("ada", "team-create", "onemore")["error"])
        self.assertTrue(self.ask("kai", "team-create", "onemore")["ok"], "each person has their own count")

    def test_removing_teams_doesnt_give_new_messages_to_send(self):
        for i in range(sbteam.A_DAY["create"]):
            self.assertTrue(self.ask("ada", "team-create", f"team{i}", "kai", "lin")["ok"])
            self.assertTrue(self.ask("ada", "team-rm", f"team{i}")["ok"])
        self.assertEqual(len(self.told), sbteam.A_DAY["invite"])
        self.assertIn("tomorrow", self.ask("ada", "team-create", "onemore")["error"])
        self.assertTrue(self.ask("kai", "team-create", "kais")["ok"])
        self.assertTrue(self.ask("boss", "team-create", "bosss", "ada")["ok"], "the owner has no limit")
        with mock.patch.object(sbteam.time, "time", lambda now=time.time(): now + 86401):
            self.assertTrue(self.ask("ada", "team-create", "onemore", "lin")["ok"])


if __name__ == "__main__":
    unittest.main()
