"""Workspaces (lib/sbworkspace.py): a project's database and app on another machine. Real Git repositories in one folder
per machine, a project whose "database" is a file, no network, SSH, Docker or T3:
    python3 -m unittest tests.test_workspace -v"""

import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401
import sbworkspace as ws  # noqa: E402

GB = 1 << 30
CALM = {"level": "calm", "load5": 0.1, "ncpu": 8, "mem_avail_b": 20 * GB, "mem_total_b": 32 * GB}
RECIPE = {"base": "dev", "slots": 2, "memory_gb": 2, "up": "scripts/db up $SLOT", "down": "scripts/db down $SLOT",
          "env": "scripts/db env $SLOT", "check": 'test "$DB" = "db-$SLOT"', "secrets": ["SEED"]}
DB = """#!/usr/bin/env bash
f=$HOME/dbs/$2; mkdir -p "$HOME/dbs"
case $1 in
up) [ ! -e "$f" ] || exit 1; [ ! -e "$HOME/broken" ] || exit 1; echo "$PWD" >"$f" ;;
down) rm -f "$f" ;;
env) [ -e "$f" ] && echo "export DB=db-$2" ;;
esac
"""


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.net", *a], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


class Machines(unittest.TestCase):
    """birchbox (home) has the project; oakbox and elmbox are empty."""
    def setUp(self):
        self.top, self.disk = tempfile.mkdtemp(), 100
        self.addCleanup(shutil.rmtree, self.top, True)
        self.birch, self.oak, self.elm = (os.path.join(self.top, n) for n in ("birch", "oak", "elm"))
        for d in (self.birch, self.oak, self.elm):
            os.makedirs(d)
        self.origin, self.root = os.path.join(self.top, "origin.git"), os.path.join(self.birch, "shop")
        git(self.top, "init", "-q", "--bare", self.origin)
        git(self.top, "init", "-q", "-b", "dev", self.root)
        write(os.path.join(self.root, "scripts/db"), DB, 0o755)
        write(os.path.join(self.root, "app.txt"), "one\n")
        write(os.path.join(self.root, ".gitignore"), ".env*\nnode_modules\nnotes/\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "first")
        git(self.root, "remote", "add", "origin", self.origin)
        git(self.root, "push", "-q", "origin", "dev")
        self.req = {"name": "shop", "key": "github.com/ada/shop", "url": self.origin, "root": self.root, "tree": self.root,
                    "sha": "", "recipe": RECIPE, "base": "dev", "home": "birchbox", "to": "oakbox", "others": {"elmbox": ""},
                    "dest": ""}
        # a path another machine would reach over SSH is just a path here
        for p in (mock.patch.dict(os.environ, {"HOME": self.elm}), mock.patch.object(ws, "NICE", ()),
                  mock.patch.object(ws.shutil, "disk_usage", lambda path: types.SimpleNamespace(free=self.disk * GB))):
            p.start()
            self.addCleanup(p.stop)

    def rehearse(self, **kw):
        return ws.rehearse(self.oak, {**self.req, **kw}, "ada", lambda: CALM, lambda path, name: (True, ""), lambda t: None)

    def checkout(self, name="t1", branch="fix/cart"):
        path = os.path.join(self.oak, "trees", name)
        git(os.path.join(self.oak, "shop"), "worktree", "add", "-q", "-b", branch, path, "dev")
        return path

    def arrive(self, name="t1", branch="fix/cart", **kw):
        main = os.path.join(self.oak, "shop")
        with mock.patch.object(ws, "refresh_base", side_effect=lambda *a: self.checkout(name, branch)):
            rec = ws.arrive(self.oak, {**self.req, **kw}, "ada", wait=10)
        self.assertTrue(rec, main)
        return rec


class Placement(unittest.TestCase):
    def test_only_rehearse_on_a_roomy_machine_with_a_suitable_link(self):
        w = mock.Mock()
        w.here.return_value = "birchbox"
        w.refresh.return_value = {n: {} for n in ("elmbox", "oakbox", "ashbox")}
        here = dict(CALM)
        w.numbers.return_value = [{"name": "birchbox", "data": here}, {"name": "oakbox", "data": CALM},
                                  {"name": "elmbox", "data": CALM}, {"name": "ashbox", "data": dict(CALM, wifi=True)}]
        with mock.patch.object(ws, "load", return_value=RECIPE), mock.patch.object(ws, "contents_id"), \
                mock.patch.object(ws, "request"), mock.patch.object(ws, "on_other", return_value={}) as run:
            self.assertEqual(ws.prepare(w, "/project")["on"], "elmbox")
            here["wifi"] = True
            self.assertIn("error", ws.prepare(w, "/project"))
            self.assertEqual(run.call_count, 1)
            self.assertEqual(ws.prepare(w, "/project", "ashbox")["on"], "ashbox")


class Rehearsal(Machines):
    def test_a_machine_is_ready_after_one_whole_start_and_leaves_nothing_running(self):
        r = self.rehearse()
        self.assertEqual(set(r["times"]), {"up", "check"})
        self.assertIn("github.com/ada/shop", ws.ready_info(self.oak))
        self.assertEqual(os.listdir(os.path.join(self.oak, "dbs")), [])
        self.assertEqual(len(git(os.path.join(self.oak, "shop"), "worktree", "list").splitlines()), 1)
        env = os.path.join(self.oak, "shop/.env.local")
        self.assertRegex(ws.read_text(env), r"^SEED=[0-9a-f]{64}\n$")
        self.assertEqual(os.stat(env).st_mode & 0o777, 0o600)

    def test_a_failed_one_cleans_up_and_is_not_ready(self):
        write(os.path.join(self.oak, "broken"), "")
        with self.assertRaisesRegex(ws.Trouble, "up failed"):
            self.rehearse()
        self.assertEqual(ws.ready_info(self.oak), {})
        self.assertEqual(os.listdir(os.path.join(self.oak, "dbs")), [])
        self.assertEqual(len(git(os.path.join(self.oak, "shop"), "worktree", "list").splitlines()), 1)

    def test_unpushed_base_comes_along_and_other_work_there_is_left_alone(self):
        write(os.path.join(self.root, "app.txt"), "two\n")
        git(self.root, "commit", "-qam", "only at home")
        self.rehearse()
        self.assertEqual(ws.read_text(os.path.join(self.oak, "shop/app.txt")), "two\n")
        git(os.path.join(self.oak, "shop"), "commit", "-q", "--allow-empty", "-m", "theirs")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "ours")
        with self.assertRaisesRegex(ws.Trouble, "work of its own"):
            self.rehearse()
        git(os.path.join(self.oak, "shop"), "remote", "set-url", "origin", "https://github.com/bob/other")
        with self.assertRaisesRegex(ws.Trouble, "different repo"):
            self.rehearse()

    def test_starts_at_the_same_moment_can_all_fetch_the_base(self):
        self.rehearse()
        git(self.root, "commit", "-q", "--allow-empty", "-m", "newer")
        main, src, bad = os.path.join(self.oak, "shop"), self.root, []

        def one():
            try:
                ws.refresh_base(main, self.req, src)
            except ws.Trouble as ex:
                bad.append(ex)
        ts = [threading.Thread(target=one) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual((bad, git(main, "log", "-1", "--format=%s", "dev")), ([], "newer"))

    def test_only_a_calm_machine_without_productions_key_and_one_at_a_time(self):
        def rehearse(data=CALM, **kw):
            ws.rehearse(self.oak, {**self.req, "recipe": {**RECIPE, **kw}}, "ada", lambda: data, None)
        with self.assertRaisesRegex(ws.Trouble, "busy"):
            rehearse({**CALM, "load5": 6})
        with self.assertRaisesRegex(ws.Trouble, "memory"):
            rehearse({**CALM, "mem_avail_b": 5 * GB})
        self.disk = 19
        with self.assertRaisesRegex(ws.Trouble, "disk"):
            rehearse()
        self.disk = 100
        write(os.path.join(self.oak, ".config/shop/token"), "x")
        with self.assertRaisesRegex(ws.Trouble, "must stay at home"):
            rehearse(absent=["~/.config/shop/token"])
        with ws.locked(os.path.join(ws.base_dir(self.oak), "rehearsal.lock")), self.assertRaisesRegex(ws.Trouble, "another"):
            rehearse()

    def test_ready_ends_with_the_settings_the_age_and_a_failed_start(self):
        self.assertNotEqual(ws.recipe_id(RECIPE), ws.recipe_id({**RECIPE, "slots": 3}))
        self.rehearse()
        self.assertEqual(ws.ready_info(self.oak, time.time() + ws.READY_FOR + 1), {})
        write(os.path.join(self.oak, "broken"), "")
        self.assertEqual(self.arrive()["state"], "failed")
        self.assertEqual(ws.ready_info(self.oak), {})

    def test_what_the_commands_read_counts(self):
        a = ws.contents_id(self.root, RECIPE)
        write(os.path.join(self.root, "app.txt"), "two\n")
        git(self.root, "commit", "-qam", "app")
        self.assertEqual(ws.contents_id(self.root, RECIPE), a)
        write(os.path.join(self.root, "supabase/migrations/2_x.sql"), "select 1;")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "migration")
        self.assertNotEqual(ws.contents_id(self.root, RECIPE), a)

    def test_who_else_can_read_docker(self):
        u = types.SimpleNamespace
        g = u(gr_mem=["ada", "bob"], gr_gid=9)
        self.assertEqual(ws.docker_readers("ada", g, [u(pw_name="root", pw_gid=9), u(pw_name="eve", pw_gid=9)]), ["bob", "eve"])

    def test_a_wrong_file_says_what_is_wrong(self):
        for bad in ({"up": "x"}, {**RECIPE, "slot": 3}, {**RECIPE, "stay": "merge"}, {**RECIPE, "carry": [{"volume": "v"}]}):
            with self.assertRaises(ws.Trouble):
                ws.check_recipe(dict(bad))
        self.assertEqual(ws.check_recipe({**RECIPE, "up": "docker compose up -d"})["slots"], 1)       # can't be kept apart


class Arrive(Machines):
    def setUp(self):
        super().setUp()
        self.rehearse()

    def test_two_agents_of_one_project_get_their_own_and_the_third_is_told(self):
        a, b, c = (self.arrive(f"t{i}", f"b{i}") for i in range(3))
        self.assertEqual([a["slot"], b["slot"], c["slot"]], [1, 2, 0])
        self.assertIn("export DB=db-2", ws.env_text(self.oak, os.path.join(b["worktree"], "scripts")))
        self.assertIn("in use", c["why"])
        with self.assertRaisesRegex(ws.Trouble, "every slot"):
            ws.env_text(self.oak, c["worktree"])
        self.assertTrue(ws.ready_info(self.oak))      # full isn't broken

    def test_the_checkout_gets_the_commit_that_exists_only_at_home(self):
        tree = os.path.join(self.birch, "t")
        git(self.root, "worktree", "add", "-q", "-b", "wip", tree)
        write(os.path.join(tree, "app.txt"), "wip\n")
        git(tree, "commit", "-qam", "wip")
        rec = self.arrive(sha=git(tree, "rev-parse", "HEAD"), tree=tree)
        self.assertEqual(ws.read_text(os.path.join(rec["worktree"], "app.txt")), "wip\n")

    def test_a_checkout_that_may_be_another_starts_is_not_moved_to_this_ones_commit(self):
        ws.sbbalance.locked_store(os.path.join(ws.base_dir(self.oak), "arriving.json"))(
            lambda s: s.update(other=[time.time(), "b" * 40]))
        with mock.patch.object(ws, "pin", side_effect=AssertionError("moved")):
            self.assertEqual(self.arrive(sha="a" * 40)["state"], "ready")

    def test_an_older_checkout_is_never_taken(self):
        self.checkout("old", "old")
        time.sleep(0.05)
        self.assertIsNone(ws.new_checkout(self.oak, os.path.join(self.oak, "shop"), time.time() + 1))

    def test_services_go_when_the_checkout_does(self):
        rec = self.arrive()
        self.assertEqual(ws.tick(self.oak), 1)
        self.assertEqual(os.listdir(os.path.join(self.oak, "dbs")), ["1"])
        shutil.rmtree(rec["worktree"])
        self.assertEqual(ws.tick(self.oak), 0)
        self.assertEqual(os.listdir(os.path.join(self.oak, "dbs")), [])

    def test_a_start_cut_off_by_a_restart_is_started_again_once(self):
        rec = self.arrive()
        os.remove(os.path.join(self.oak, "dbs", "1"))
        ws.put(self.oak, {**rec, "state": "starting", "boot": "the one before"})
        starts, real, out = [], ws.start, []
        with mock.patch.object(ws, "start", lambda *a: (starts.append(1), real(*a))[1]):
            ts = [threading.Thread(target=lambda: out.append(ws.env_text(self.oak, rec["worktree"]))) for _ in range(4)]
            for t in ts:
                t.start()
            for t in ts:
                t.join()
        self.assertEqual((len(starts), out), (1, ["export DB=db-1\n"] * 4))

    def test_an_agent_that_asks_before_its_start_has_arrived_waits_for_it(self):
        tree = self.checkout()
        out = []
        t = threading.Thread(target=lambda: out.append(ws.env_text(self.oak, tree)))
        t.start()
        time.sleep(0.5)
        self.assertEqual(out, [])
        with mock.patch.object(ws, "refresh_base"):
            ws.arrive(self.oak, self.req, "ada", wait=10)
        t.join(20)
        self.assertEqual(out, ["export DB=db-1\n"])
        with self.assertRaisesRegex(ws.Trouble, "no workspace"):       # at home there is nothing to wait for
            ws.env_text(self.birch, self.root)

    def test_asleep_after_a_quiet_half_day_and_back_when_asked(self):
        rec = self.arrive()
        ws.tick(self.oak)
        ws.tick(self.oak, time.time() + ws.SLEEP_AFTER + 60)
        self.assertEqual((ws.live(self.oak)[0]["state"], os.listdir(os.path.join(self.oak, "dbs"))), ("asleep", []))
        self.assertIn("DB=db-1", ws.env_text(self.oak, rec["worktree"]))


class WayBack(Machines):
    def setUp(self):
        super().setUp()
        self.rehearse()
        self.rec = self.arrive()
        self.tree = self.rec["worktree"]

    def test_everything_is_at_home_and_the_agent_notices_nothing(self):
        write(os.path.join(self.tree, "done.txt"), "committed\n")
        git(self.tree, "add", "done.txt")
        git(self.tree, "commit", "-qm", "done")
        write(os.path.join(self.tree, "app.txt"), "half\n")
        write(os.path.join(self.tree, "new.txt"), "new\n")
        write(os.path.join(self.tree, "notes/plan.md"), "ignored\n")
        write(os.path.join(self.tree, "node_modules/x"), "")
        os.remove(os.path.join(self.tree, "scripts/db"))
        git(self.tree, "add", "app.txt")
        before = git(self.tree, "status", "--porcelain=v2")
        rec = ws.save(self.oak, self.rec)
        self.assertEqual(git(self.tree, "status", "--porcelain=v2"), before)
        self.assertEqual((rec["saved"]["at"], rec["saved"]["ignored"], rec["saved"]["uncommitted"]), ("home", ["notes"], 3))
        self.assertEqual(git(self.root, "log", "-1", "--format=%s", "fix/cart"), "done")
        self.assertNotIn("treehouse", git(self.origin, "for-each-ref"))        # never to the project's origin
        shutil.rmtree(self.oak)                                                # the machine is gone
        row = ws.saved_work(self.root)[0]
        self.assertIn("notes", row["text"])
        back = ws.restore(self.root, row["id"], self.birch)
        self.assertEqual({ln.split()[-1] for ln in git(back, "status", "--porcelain").splitlines()},
                         {"app.txt", "new.txt", "scripts/db"})
        self.assertEqual(ws.read_text(os.path.join(back, "app.txt")), "half\n")
        self.assertEqual(git(back, "log", "-1", "--format=%s"), "done")

    def test_a_save_cut_off_by_a_restart_does_not_stop_the_next(self):
        gd = git(self.tree, "rev-parse", "--absolute-git-dir")
        for n in ("treehouse-index", "treehouse-index.lock"):
            write(os.path.join(gd, n), "half")
        self.assertEqual(ws.save(self.oak, self.rec)["saved"]["at"], "home")
        self.assertEqual([n for n in os.listdir(gd) if n.startswith("treehouse-index-")], [])

    def test_unchanged_work_is_not_sent_again(self):
        one = ws.save(self.oak, self.rec)
        with mock.patch.object(ws, "push_one", side_effect=AssertionError("pushed")):
            self.assertEqual(ws.save(self.oak, one), one)

    def test_nothing_at_home_is_overwritten(self):
        rec = ws.save(self.oak, self.rec)
        git(self.root, "update-ref", rec["saved"]["ref"], "dev")               # someone changed it at home
        git(self.root, "branch", "-f", "fix/cart", git(self.root, "commit-tree", "dev^{tree}", "-m", "other"))
        git(self.tree, "commit", "-q", "--allow-empty", "-m", "more")
        new = ws.save(self.oak, rec)
        self.assertNotEqual(new["saved"]["ref"], rec["saved"]["ref"])
        self.assertEqual(len(new["saved"]["notes"]), 2)
        self.assertEqual(git(self.root, "log", "-1", "--format=%s", "fix/cart"), "other")
        self.assertEqual(len(ws.saved_work(self.root)), 2)
        git(self.tree, "commit", "-q", "--allow-empty", "-m", "again")         # and it stays with the new name
        self.assertEqual(ws.save(self.oak, new)["saved"]["ref"], new["saved"]["ref"])

    def test_home_off_another_machine_takes_it_and_home_gets_it_later(self):
        first = ws.save(self.oak, self.rec)
        write(os.path.join(self.tree, "new.txt"), "new\n")
        os.rename(self.root, self.root + ".off")
        rec = ws.save(self.oak, first)
        self.assertEqual(rec["saved"]["at"], "elmbox")
        safe = os.path.join(self.elm, ws.DIR_REL, "safe/shop.git")
        self.assertEqual(git(safe, "show", rec["saved"]["ref"] + ":new.txt"), "new")
        os.rename(self.root + ".off", self.root)
        back = ws.save(self.oak, rec)["saved"]
        self.assertEqual((back["at"], back["notes"], back["ref"]), ("home", [], first["saved"]["ref"]))
        self.assertEqual(len(ws.saved_work(self.root)), 1)

    def test_no_machine_takes_it_is_said_and_services_stay(self):
        os.rename(self.root, self.root + ".off")
        ws.put(self.oak, {**self.rec, "others": {}})
        ws.tick(self.oak)
        self.assertIn("no other machine took", ws.live(self.oak)[0]["save_error"])
        self.assertEqual(os.listdir(os.path.join(self.oak, "dbs")), ["1"])

    def test_a_huge_new_file_is_named_not_sent(self):
        with mock.patch.object(ws, "MAX_FILE", 10):
            write(os.path.join(self.tree, "video[1].mp4"), "x" * 11)
            self.assertEqual(ws.save(self.oak, self.rec)["saved"]["big"], ["video[1].mp4"])

    def test_old_saved_work_goes_only_when_it_is_somewhere_else(self):
        ws.save(self.oak, self.rec)
        now, week = time.time(), ws.KEEP_MERGED + 60
        self.assertEqual(ws.prune(self.root, now + 60), 0)
        self.assertEqual(ws.prune(self.root, now + week), 1)                    # all on a branch here
        write(os.path.join(self.tree, "new.txt"), "new\n")
        ws.save(self.oak, {**ws.live(self.oak)[0], "saved": None})
        self.assertEqual(ws.prune(self.root, now + week), 0)
        self.assertEqual(ws.prune(self.root, now + ws.KEEP_SAVED + 60), 1)


def grab(root, gate, q):
    gate.wait(20)
    q.put(ws.reserve(root, "migration", "9934", os.path.basename(root)))


class Claims(Machines):
    def clone(self, name):
        path = os.path.join(self.top, name)
        git(self.top, "clone", "-q", self.origin, path)
        return path

    def test_machines_that_ask_at_the_same_moment_one_gets_it(self):
        ctx = multiprocessing.get_context("fork")
        for round_ in range(3):
            gate, q = ctx.Barrier(6), ctx.Queue()
            ps = [ctx.Process(target=grab, args=(self.clone(f"m{round_}-{i}"), gate, q)) for i in range(6)]
            for x in ps:
                x.start()
            self.assertEqual(sorted(q.get(timeout=60) for _ in ps), [False] * 5 + [True])
            for x in ps:
                x.join()
            self.assertTrue(ws.drop_claim(self.root, "migration", "9934"))

    def test_a_claim_says_only_number_branch_and_time(self):
        self.assertTrue(ws.reserve(self.root, "migration", "9934", "fix/cart"))
        text = git(self.origin, "log", "-1", "--format=%an %ae%n%B", "refs/treehouse/claims/migration/9934")
        self.assertRegex(text, r"^treehouse treehouse@localhost\nmigration 9934\n\nBranch: fix/cart\nId: [0-9a-f]{16}$")

    def test_no_origin_no_number(self):
        shutil.move(self.origin, self.origin + ".off")
        with self.assertRaisesRegex(ws.Trouble, "don't pick one"):
            ws.reserve(self.root, "migration", "9934", "x")

    def test_the_projects_own_next_number_skips_what_others_took(self):
        write(os.path.join(self.root, "scripts/next"), 'n=$(cat .n 2>/dev/null || echo 9932); echo $((n+1)) | tee .n\n')
        other = self.clone("other")
        ws.reserve(other, "migration", "9933", "x")
        with mock.patch.object(ws, "load", return_value={"claim": {"migration": "bash scripts/next"}}):
            self.assertEqual(ws.claim(self.root, self.birch, "migration"), "9934")

    def test_a_project_script_that_claims_by_itself_is_not_refused_its_own_number(self):
        with mock.patch.dict(os.environ, TREEHOUSE_CLAIMING="migration"):
            self.assertEqual(ws.claim(self.root, self.birch, "migration", "9933"), "9933")
        self.assertEqual(ws.claims(self.root, "migration"), set())
        self.assertEqual(ws.claim(self.root, self.birch, "migration", "9933"), "9933")
        self.assertEqual(ws.claims(self.root, "migration"), {"9933"})

    def test_without_a_shared_way_a_moved_agent_gets_no_number(self):
        self.req["recipe"] = {**RECIPE, "locked": [".git/numbers"]}
        self.rehearse()
        rec = self.arrive()
        with self.assertRaisesRegex(ws.Trouble, "only on birchbox"):
            ws.claim(rec["worktree"], self.oak, "migration")
        with self.assertRaises(PermissionError):
            write(os.path.join(self.oak, "shop/.git/numbers/9934"), "x", 0o644)


if __name__ == "__main__":
    unittest.main()
