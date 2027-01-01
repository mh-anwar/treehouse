"""Weekly safe cleanup (lib/sbweekly.py): what it picks, and above all what it never touches: Docker volumes,
tagged images and containers, ~/keep, git repos, ~/.claude, ~/.codex, ~/.t3, anything through a symlink.
    python3 -m unittest tests.test_weekly_clean -v"""

import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbweekly  # noqa: E402

DAY = 86400


def touch(path, data="x" * 100, age_days=0):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(data)
    if age_days:
        t = time.time() - age_days * DAY
        os.utime(path, (t, t))


class Home(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="sbweekly-"))
        h = self.home
        # things that must go
        for rel in (".npm/_cacache/content-v2/aa", ".cache/go-build/00/a-d", ".cache/sccache/x/y",
                    ".cache/pip/http/z", ".cache/node-gyp/22.0.0/include/node.h", ".cache/google-chrome/Default/c"):
            touch(os.path.join(h, rel))
        touch(os.path.join(h, ".cache/google-chrome-for-testing-headless/scoped_dirOLD/f"), age_days=3)
        os.utime(os.path.join(h, ".cache/google-chrome-for-testing-headless/scoped_dirOLD"),
                 (time.time() - 3 * DAY,) * 2)
        touch(os.path.join(h, ".cache/google-chrome-for-testing-headless/scoped_dirNEW/f"))
        for b in ("chromium-1248", "chromium-1254", "chromium_headless_shell-1248", "chromium_headless_shell-1254",
                  "ffmpeg-1013", "firefox-1555"):
            touch(os.path.join(h, ".cache/ms-playwright", b, "bin"))
        touch(os.path.join(h, ".cache/ms-playwright/.links/abc"))
        os.makedirs(os.path.join(h, ".cache/ms-playwright/daemon"))
        # things that must never go
        self.never = [
            "keep/.cache/pip/important", "keep/.npm/_cacache/x",
            ".claude/projects/session.jsonl", ".codex/sessions/s.jsonl", ".t3/runtime/versions/1/t3",
            "proj/.cache/pip/f", "proj/node_modules/x", ".cache/uv/archive-v0/x",
            ".local/share/docker/volumes/db/_data/PG_VERSION", ".local/share/docker/image/overlay2/repositories.json",
            ".config/google-chrome/Default/Preferences", ".cache/other-tool/data",
        ]
        for rel in self.never:
            touch(os.path.join(h, rel), age_days=60)
        os.makedirs(os.path.join(h, "proj", ".git"))
        # a repo whose cache-looking folder sits where a cache would be: ~/.npm is a git repo
        os.makedirs(os.path.join(h, ".cache", "pip-repo"))

    def tearDown(self):
        shutil.rmtree(self.home, ignore_errors=True)

    def picked(self, **kw):
        return {os.path.relpath(p, self.home) for p, _ in sbweekly.select_targets(self.home, **kw)}

    def test_uv_cache_shared_with_projects_is_pruned_not_cleared(self):
        """Clearing the cache frees nothing of a file that a project's .venv still links to."""
        uv = os.path.join(self.home, ".cache/uv")
        shutil.rmtree(uv)
        big = os.path.join(uv, "archive-v0/pkg/lib.so")
        touch(big, "x" * (3 << 20))
        plan = {"uv_clean_gb": 2 / 1024}

        def commands():
            with mock.patch.object(sbweekly.sbclean, "_tool", return_value=("/bin/true", "/bin")):
                return [(r["path"], r["bytes"]) for r in sbweekly.native_pruners(self.home, plan, {"pnpm"}, True)]
        (cmd, freed), = commands()
        self.assertEqual(cmd, "uv cache clean")
        self.assertGreaterEqual(freed, 3 << 20)
        os.link(big, os.path.join(uv, "second-name"))  # both names are in the cache: it still all comes back
        self.assertEqual(commands()[0][0], "uv cache clean")
        os.link(big, os.path.join(self.home, "proj", "lib.so"))
        self.assertEqual(commands(), [("uv cache prune", 0)])

    def test_selects_rebuildable_caches(self):
        got = self.picked()
        for rel in (".npm/_cacache/content-v2", ".cache/go-build/00", ".cache/sccache/x", ".cache/pip/http",
                    ".cache/node-gyp/22.0.0", ".cache/google-chrome/Default",
                    ".cache/google-chrome-for-testing-headless/scoped_dirOLD",
                    ".cache/ms-playwright/chromium-1248", ".cache/ms-playwright/chromium_headless_shell-1248"):
            self.assertIn(rel, got)

    def test_playwright_keeps_newest_of_each_browser_and_bookkeeping(self):
        got = self.picked()
        for rel in ("chromium-1254", "chromium_headless_shell-1254", "ffmpeg-1013", "firefox-1555", ".links",
                    "daemon"):
            self.assertNotIn(f".cache/ms-playwright/{rel}", got)

    def test_recent_headless_run_stays(self):
        self.assertNotIn(".cache/google-chrome-for-testing-headless/scoped_dirNEW", self.picked())

    def test_never_targets_keep_agents_repos_docker_data(self):
        got = self.picked()
        for rel in got:
            top = rel.split(os.sep)[0]
            self.assertNotIn(top, ("keep", ".claude", ".codex", ".t3", "proj", ".local", ".config"), rel)
        for rel in self.never:
            self.assertFalse(any(rel == g or rel.startswith(g + os.sep) for g in got), rel)

    def test_running_tool_leaves_its_cache(self):
        got = self.picked(running={"npm", "go", "chrome"})
        self.assertFalse(any(g.startswith((".npm/", ".cache/go-build/", ".cache/google-chrome/")) for g in got))
        self.assertIn(".cache/pip/http", got)

    def test_in_use_build_stays(self):
        old = os.path.join(self.home, ".cache/ms-playwright/chromium-1248")
        got = self.picked(in_use={os.path.join(old, "bin")})
        self.assertNotIn(".cache/ms-playwright/chromium-1248", got)

    def test_symlinked_cache_into_keep_is_refused(self):
        shutil.rmtree(os.path.join(self.home, ".cache/pip"))
        os.symlink(os.path.join(self.home, "keep/.cache/pip"), os.path.join(self.home, ".cache/pip"))
        got = self.picked()
        self.assertFalse(any(g.startswith(".cache/pip") for g in got))
        self.assertIsNotNone(sbweekly.safe_target(os.path.join(self.home, ".cache/pip/important"), self.home))

    def test_cache_inside_git_repo_is_refused(self):
        os.makedirs(os.path.join(self.home, ".cache/go-build/.git"))
        self.assertEqual(sbweekly.safe_target(os.path.join(self.home, ".cache/go-build/00"), self.home),
                         "inside a git repository")
        self.assertFalse(any(g.startswith(".cache/go-build/") for g in self.picked()))

    def test_safe_target_refuses_everything_outside_the_list(self):
        h = self.home
        for rel in ("keep/x", ".claude/x", ".codex/x", ".t3/x", "proj/.cache/pip/f", ".cache/other-tool/data",
                    ".local/share/docker/volumes/db", ".bashrc", "proj"):
            self.assertIsNotNone(sbweekly.safe_target(os.path.join(h, rel), h), rel)
        self.assertIsNotNone(sbweekly.safe_target("/etc/passwd", h))
        self.assertIsNotNone(sbweekly.safe_target(os.path.join(h, ".cache/pip/../../keep/x"), h))
        self.assertIsNone(sbweekly.safe_target(os.path.join(h, ".cache/pip/http"), h))

    def test_run_user_deletes_only_selected(self):
        with mock.patch.dict(os.environ, {"HOME": self.home}), \
                mock.patch.object(sbweekly, "docker_pass", return_value=[]), \
                mock.patch.object(sbweekly, "native_pruners", return_value=[]), \
                mock.patch.object(sbweekly.sbclean, "my_paths", return_value=set()), \
                mock.patch.object(sbweekly, "running_tools", return_value=set()):
            dry = sbweekly.run_user({"dry_run": True})
            self.assertTrue(os.path.exists(os.path.join(self.home, ".cache/pip/http/z")))
            self.assertGreater(dry["freed"], 0)
            rep = sbweekly.run_user({"dry_run": False})
        self.assertEqual(rep["freed"], dry["freed"])
        self.assertFalse(os.path.exists(os.path.join(self.home, ".cache/pip/http")))
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".cache/pip")))  # the folder itself stays
        self.assertTrue(os.path.isdir(os.path.join(self.home, ".cache/ms-playwright/chromium-1254")))
        for rel in self.never:
            self.assertTrue(os.path.exists(os.path.join(self.home, rel)), rel)


class Docker(unittest.TestCase):
    def test_only_safe_docker_prunes(self):
        cmds = sbweekly.docker_commands("/run/user/1000/docker.sock")
        self.assertEqual(len(cmds), 3)
        flat = [a for args, _ in cmds for a in args]
        for bad in ("volume", "volumes", "--volumes", "system", "rm", "rmi", "network", "kill", "stop", "container"):
            self.assertNotIn(bad, flat)
        (b, _), (a, _), (i, _) = cmds
        self.assertEqual(b[2:4], ["builder", "prune"])
        self.assertIn("until=168h", b)
        self.assertEqual(a[2:5], ["image", "prune", "--all"])
        self.assertIn("until=720h", a)                       # never an image newer than 30 days
        self.assertEqual(i[2:], ["image", "prune", "--force"])  # untagged (dangling) images
        self.assertEqual(b[:2], ["-H", "unix:///run/user/1000/docker.sock"])

    def test_stopped_containers_with_data_are_kept(self):
        now = time.mktime(time.strptime("2026-12-12 12:00", "%Y-%m-%d %H:%M"))
        lines = ["aaa\t2026-10-01 10:00:00 -0500 EST\t",                  # old, no volume: removed
                 "bbb\t2026-10-01 10:00:00 -0500 EST\tmongo_data",        # old, a volume: kept (an idle DB)
                 "ccc\t2026-10-01 10:00:00 -0500 EST\t3f9c1d0e,/srv/x",   # anonymous volume/bind: kept
                 "ddd\t2026-12-01 10:00:00 -0500 EST\t",                  # newer than 30 days: kept
                 "garbage"]
        self.assertEqual(sbweekly.stale_containers(lines, now), ["aaa"])

    def test_only_long_stopped_non_databases_go(self):
        now = time.time()
        old, new = "2026-01-01T00:00:00.1Z", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400))
        info = [{"Id": "a", "Name": "/x", "Config": {"Image": "node:20"}, "State": {"FinishedAt": old}},
                {"Id": "b", "Name": "/pg", "Config": {"Image": "postgres:16"}, "State": {"FinishedAt": old}},
                {"Id": "c", "Name": "/y", "Config": {"Image": "node:20"}, "State": {"FinishedAt": new}},
                {"Id": "d", "Name": "/z", "Config": {"Image": "alpine"}, "Created": old,
                 "State": {"FinishedAt": "0001-01-01T00:00:00Z"}}]
        # a database keeps its data in its container without a volume; c was made long ago but ran yesterday
        self.assertEqual(sbweekly.long_stopped(info, now), ["a", "d"])

    def test_missing_socket_never_starts_a_daemon(self):
        with mock.patch.object(sbweekly, "_docker") as run:
            self.assertEqual(sbweekly.docker_pass("/nonexistent/docker.sock", False, "x"), [])
            run.assert_not_called()

    def test_reclaimed_parsed(self):
        self.assertEqual(sbweekly.parse_size("1.5GB"), 1_500_000_000)
        self.assertEqual(sbweekly.parse_size("512kB"), 512_000)
        self.assertEqual(sbweekly.parse_size("374.2M"), int(374.2 * 1024 ** 2))
        self.assertEqual(sbweekly.parse_size("0B"), 0)
        m = sbweekly.TOTAL_RE.search("Deleted build cache objects:\nabc\n\nTotal:\t2.1GB\n")
        self.assertEqual(sbweekly.parse_size(m.group(1)), 2_100_000_000)
        m = sbweekly.TOTAL_RE.search("Deleted Images:\ndeleted: sha256:x\n\nTotal reclaimed space: 30MB\n")
        self.assertEqual(sbweekly.parse_size(m.group(1)), 30_000_000)


class Schedule(unittest.TestCase):
    def at(self, day):  # a timestamp on the given weekday, noon local time
        t = time.mktime(time.strptime("2026-11-23 12:00", "%Y-%m-%d %H:%M"))  # a Monday
        return t + sbweekly.DAYS.index(day) * DAY

    def test_due_on_the_day_once_a_week(self):
        cfg = {"WEEKLY_CLEAN": "1", "WEEKLY_CLEAN_DAY": "Sun"}
        sun = self.at("Sun")
        self.assertTrue(sbweekly.due(cfg, None, sun))           # never ran: waits for the day
        self.assertFalse(sbweekly.due(cfg, None, self.at("Sat")))
        self.assertFalse(sbweekly.due(cfg, sun - 3600, sun))    # already ran today
        self.assertTrue(sbweekly.due(cfg, sun - 7 * DAY, sun))
        self.assertTrue(sbweekly.due(cfg, self.at("Tue") - 9 * DAY, self.at("Tue")))  # overdue: any day
        self.assertFalse(sbweekly.due(cfg, sun - 6.5 * DAY, self.at("Sat")))

    def test_off_and_bad_day(self):
        self.assertFalse(sbweekly.due({"WEEKLY_CLEAN": "0", "WEEKLY_CLEAN_DAY": "Sun"}, None, self.at("Sun")))
        self.assertEqual(sbweekly.weekday({"WEEKLY_CLEAN_DAY": "wednesday"}), "Wed")
        self.assertEqual(sbweekly.weekday({"WEEKLY_CLEAN_DAY": "someday"}), "Sun")

    def test_event_reasons_are_from_a_fixed_list(self):
        rows = [{"reason": "pip cache", "bytes": 5}, {"reason": "\x1b[31mevil", "bytes": 7},
                {"reason": "pip cache", "bytes": 1}, {"reason": "Docker build cache", "bytes": 0}]
        self.assertEqual(sbweekly.by_reason(rows), {"pip cache": 6, "other": 7})


class JanitorBusy(unittest.TestCase):
    """The janitor skips an account whose agent is mid-turn and doesn't stamp it (retried next run)."""

    def setUp(self):
        lib = sbtestenv.LIB
        loader = importlib.machinery.SourceFileLoader("sbjan_weekly", os.path.join(lib, "sharedbox-janitor"))
        self.jan = importlib.util.module_from_spec(importlib.util.spec_from_loader("sbjan_weekly", loader))
        loader.exec_module(self.jan)

    def test_busy_skipped_idle_cleaned(self):
        from types import SimpleNamespace
        busy = SimpleNamespace(pw_name="busy", pw_uid=4242, pw_dir="/nonexistent")
        idle = SimpleNamespace(pw_name="idle", pw_uid=4343, pw_dir="/nonexistent")
        calls = []
        rep = {"deleted": [{"path": "/x", "bytes": 10, "reason": "pip cache"}], "freed": 10}
        j = self.jan
        with mock.patch.object(j, "weekly_accounts", return_value={"busy": busy, "idle": idle}), \
                mock.patch.object(j.sb, "busy_agents", return_value={99: (4242, "claude")}), \
                mock.patch.object(j, "user_pass", side_effect=lambda pw, *a, **k: calls.append(pw.pw_name) or rep), \
                mock.patch.object(j.sbweekly, "run_root", return_value={"deleted": [], "freed": 0}), \
                mock.patch.object(j.sb, "log_event") as ev:
            j.weekly_pass({"WEEKLY_CLEAN": "1"}, dry=False, force=True)
        self.assertEqual(calls, ["idle"])
        st = j.sb.read_json(j.WEEKLY_STATE, {})
        self.assertIn("idle", st)
        self.assertNotIn("busy", st)
        logged = [c.args[1] for c in ev.call_args_list if c.args[0] == "weekly_clean"]
        self.assertIn("idle", logged)
        self.assertNotIn("busy", logged)

    def test_low_disk_run_asks_every_account_for_the_copies_only(self):
        from types import SimpleNamespace
        plans, j = {}, self.jan
        who = {n: SimpleNamespace(pw_name=n, pw_uid=1, pw_dir="/nonexistent") for n in ("ada", "bob")}

        def run(pw, plan, *_a, **_k):
            plans[pw.pw_name] = plan
            if pw.pw_name == "ada":
                raise RuntimeError("broken home")       # must not stop bob's
            return {"deleted": [], "freed": 0}
        a = SimpleNamespace(user=None, dry_run=False)
        with mock.patch.object(j, "weekly_accounts", return_value=who), mock.patch.object(j, "user_pass", side_effect=run):
            j.low_disk_copies({"WEEKLY_CLEAN": "0"}, a)
            self.assertEqual(plans, {})
            j.low_disk_copies({"WEEKLY_CLEAN": "1"}, a)
        self.assertEqual(sorted(plans), ["ada", "bob"])
        self.assertTrue(all(p["only_mirrors"] and p["mirror_keep_days"] == sbweekly.MIRROR_LOW_DAYS for p in plans.values()))

    def test_reserve_release_runs_janitor_without_forcing_a_weekly_clean(self):
        unit = os.path.join(sbtestenv.LIB, "..", "systemd", "sharedbox-disk-freed.service")
        with open(unit) as f:
            commands = [line for line in f if line.startswith("ExecStart")]
        self.assertTrue(any("start sharedbox-janitor.service" in line for line in commands))
        self.assertFalse(any("weekly" in line for line in commands))

    def test_du_requires_a_complete_successful_summary(self):
        j = self.jan
        done = j.subprocess.CompletedProcess
        for result, expected in ((j.subprocess.TimeoutExpired("du", 600), None), (OSError(), None),
                                 (done([], 1, b"123\t/home/test\n"), None),
                                 (done([], 0, b"123\t/home/test"), None),
                                 (done([], 0, b"0\t/home/test\n"), 0),
                                 (done([], 0, b"123\t/home/test\n"), 123)):
            with self.subTest(result=result), mock.patch.object(j.subprocess, "run", side_effect=[result]):
                self.assertEqual(j.du("/home/test"), expected)

    def test_missing_quota_keeps_grace_but_cannot_authorize_cleanup(self):
        from types import SimpleNamespace
        j = self.jan
        cfg = dict(j.sb.DEFAULTS, DISK_BUDGET_GB="1", MEMORY_MAX="2G")
        args = SimpleNamespace(user="ada", dry_run=False)
        history = {"disk": 2 << 30, "disk_measured": 50, "over": True, "over_deadline": 100}
        records = {j.STATE: {"ada": {"over_since": 1}}, j.sb.USAGE: {"users": {"ada": history}}}
        reply = {"projects": [], "deleted": [], "freed": 4096}

        def run(reading):
            measure.return_value = reading
            j.cmd_run(cfg, args)
            return cleanup.call_args.args[1], records[j.sb.USAGE]["users"]["ada"]

        with mock.patch.object(j.sb, "registry", return_value={}), \
                mock.patch.object(j.sb, "friend_users", return_value={"ada": {}}), \
                mock.patch.object(j.sb, "box_load", return_value={"disk_free": 1, "disk_total": 100}), \
                mock.patch.object(j.sb, "read_json", side_effect=records.get), \
                mock.patch.object(j.sb, "write_json", side_effect=lambda k, v, mode: records.update({k: v})), \
                mock.patch.object(j, "owner_cache_passes"), mock.patch.object(j, "low_disk_copies"), \
                mock.patch.object(j.sb, "log_event") as events, mock.patch.object(j.pwd, "getpwnam"), \
                mock.patch.object(j, "du") as measure, mock.patch.object(j, "user_pass", return_value=reply) as cleanup:
            plan, row = run(None)
            self.assertIsNone(plan["usage"])
            self.assertIsNone(plan["budget"])
            self.assertFalse(plan["over_budget_delete"])
            self.assertTrue(row["disk_stale"])
            self.assertEqual((row["disk"], row["disk_measured"]), (2 << 30, 50))
            self.assertIsNone(row["over"])
            self.assertIsNone(row["over_deadline"])
            self.assertEqual(records[j.STATE]["ada"]["over_since"], 1)

            cleanup.side_effect = RuntimeError("offline")
            with mock.patch("builtins.print"):
                self.assertEqual(run(None)[1]["disk"], 2 << 30)
                self.assertEqual(run(4 << 30)[1]["disk"], 4 << 30)
            cleanup.side_effect = None
            plan, row = run(3 << 30)
            self.assertTrue(plan["over_budget_delete"])
            self.assertFalse(row["disk_stale"])
            self.assertEqual(row["disk"], (3 << 30) - 4096)
            self.assertEqual(records[j.STATE]["ada"]["over_since"], 1)
            self.assertEqual(run(0)[1]["disk"], 0)
            self.assertNotIn("over_since", records[j.STATE]["ada"])

            records.clear()
            self.assertIsNone(run(None)[1]["disk"])
            self.assertNotIn("over_since", records[j.STATE]["ada"])
            self.assertNotIn("over_budget", [call.args[0] for call in events.call_args_list])

    def test_pressure_never_defers_quota_or_two_consecutive_detail_passes(self):
        from types import SimpleNamespace
        j = self.jan
        args = SimpleNamespace(user=None, dry_run=False)
        records = {}
        modes = []

        def cleanup(pw, plan):
            modes.append(plan["defer_project_details"])
            return {"projects": [{"name": "busy", "details_deferred": modes[-1]}], "freed": 0, "deleted": []}

        cfg = dict(j.sb.DEFAULTS, MEMORY_MAX="2G")
        with mock.patch.multiple(j.sb, registry=lambda: {}, friend_users=lambda _: {"ada": {}},
                                 read_json=records.get, write_json=lambda k, v, mode: records.update({k: v}),
                                 box_load=lambda: {"disk_free": 75, "disk_total": 100},
                                 read_psi=mock.DEFAULT, log_event=mock.DEFAULT) as stats, \
                mock.patch.multiple(j, du=mock.DEFAULT, user_pass=cleanup, owner_cache_passes=mock.DEFAULT,
                                    weekly_pass=mock.DEFAULT) as actions, mock.patch.object(j.pwd, "getpwnam"):
            actions["du"].return_value = 1
            for pressure in (25, 25, 24, 25):
                stats["read_psi"].return_value = {"full": pressure}
                j.cmd_run(cfg, args)
            self.assertEqual(modes, [True, False, False, True])
            self.assertEqual(actions["du"].call_count, 4)
            self.assertFalse(records[j.sb.USAGE]["users"]["ada"]["disk_stale"])

    def test_pressure_preserves_configured_retention_on_existing_and_new_machines(self):
        from types import SimpleNamespace
        j = self.jan
        args = SimpleNamespace(user=None, dry_run=True)
        reply = {"projects": [], "deleted": [], "freed": 0}
        with mock.patch.object(j.sb, "registry", return_value={}), \
                mock.patch.object(j.sb, "friend_users", return_value={"ada": {}}), \
                mock.patch.object(j.sb, "admin_users", return_value=["bob"]), \
                mock.patch.object(j.sb, "owner_account", return_value=None), \
                mock.patch.object(j.sb, "box_load", return_value={"disk_free": 1, "disk_total": 100}), \
                mock.patch.object(j.sb, "log_event"), mock.patch.object(j.pwd, "getpwnam"), \
                mock.patch.object(j, "du", return_value=10), mock.patch.object(j, "low_disk_copies"), \
                mock.patch.object(j, "user_pass", return_value=reply) as run, mock.patch("builtins.print"):
            for extra, days in (({}, 7), ({"BOX_ROLE": "secondary", "WORKTREE_IDLE_DAYS": "12"}, 12),
                                ({"WORKTREE_IDLE_DAYS": "0"}, 0)):
                run.reset_mock()
                j.cmd_run(dict(j.sb.DEFAULTS, **extra), args)
                friend, owner = [call.args[1] for call in run.call_args_list]
                self.assertEqual(owner["cache_ttl_days"], friend["cache_ttl_days"])
                self.assertEqual(friend["worktree_idle_days"], days)
                self.assertEqual(friend["project_ttl_days"], int(j.sb.DEFAULTS["PROJECT_TTL_DAYS"]))
                self.assertTrue(friend.get("disk_pressure") and owner.get("disk_pressure"))
                self.assertEqual(friend["cache_ttl_days"], int(j.sb.DEFAULTS["CACHE_TTL_DAYS"]))

    def test_tmp_leftovers_go_sooner_on_a_low_disk(self):
        """Owner accounts have a pass of their own: it follows the low disk too. A shorter TMP_TTL_DAYS stays."""
        from types import SimpleNamespace
        plans, j = [], self.jan

        def run(_pw, plan, *_a, **_k):
            plans.append(plan["tmp_ttl_days"])
            return {"deleted": [], "freed": 0}
        a = SimpleNamespace(user=None, dry_run=False)
        cfg = {"CACHE_TTL_DAYS": "30", "TMP_TTL_DAYS": "2"}
        with mock.patch.object(j.sb, "admin_users", return_value=["ada"]), \
                mock.patch.object(j.sb, "owner_account", return_value=None), \
                mock.patch.object(j.pwd, "getpwnam"), mock.patch.object(j, "user_pass", side_effect=run):
            j.owner_cache_passes(cfg, {}, a, False)
            j.owner_cache_passes(cfg, {}, a, True)
        self.assertEqual(plans, [2, 1])
        self.assertEqual(j.tmp_ttl_days({"TMP_TTL_DAYS": "0"}, True), 0)



class ReasonsList(unittest.TestCase):
    def test_every_reason_the_code_uses_is_known(self):
        """Reasons outside REASONS are filed as "other": the Docker image prune and the container cleanup were."""
        import re
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib", "sbweekly.py")) as f:
            src = f.read()
        used = set(re.findall(r'"reason": "([^"]+)"', src)) | {r for _a, r in sbweekly.docker_commands("x")}
        used |= {"journal over the size cap", "journal entries older than the cap"}
        self.assertEqual(used - sbweekly.REASONS, set())

if __name__ == "__main__":
    unittest.main()
