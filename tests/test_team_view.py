"""The dashboard's Team work and placement cards: the summary (lib/sbteamview.py) and what it looks like (lib/sbwebteam.py).
Stdlib only, no root, no network: python3 -m unittest tests/test_team_view.py"""

import io
import json
import os
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402
import sbteam  # noqa: E402
import sbteamview as v  # noqa: E402
import sbwebpages  # noqa: E402
import sbwebteam as wt  # noqa: E402

NOW = time.time()
NAMES = {"alice": "Alice", "bob": "Bob"}


class Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base, self.dir = tmp.name, os.path.join(tmp.name, "tidepool")
        os.mkdir(self.dir)
        self.path = os.path.join(self.dir, sbteam.BOARD)
        for p in (mock.patch.dict(os.environ, SHAREDBOX_TEAMS=self.base),
                  mock.patch("sbcheckq.read_state", return_value=None)):
            p.start()
            self.addCleanup(p.stop)

    def board(self, *events):
        with open(self.path, "w") as f:
            for i, ev in enumerate(events, 1):
                f.write((ev if isinstance(ev, str) else json.dumps({"id": i, "ts": NOW - 60, "by": "alice", **ev})) + "\n")

    def answer(self):
        return v.answer({}, "alice", 2000, os.path.join(self.base, "home"), NOW)

    def team(self):
        return self.answer()["teams"][0]

    def card(self, work=None):
        with mock.patch("time.time", lambda: NOW):      # "1m ago" also when the tests before this one were slow
            return wt.team_work_card(work or self.answer(), NAMES)

    def parts(self, tasks=None, rows=(), **state):
        """The board as it is once the parts behind it add their fields; tasks: {id: fields}, rows: the plan's."""
        fold = sbteam.fold

        def folded(events):
            st = fold(events)
            for i, more in (tasks or {}).items():
                st["tasks"][i].update(more)
            return {**st, **state}
        for p in (mock.patch.object(sbteam, "fold", folded),
                  mock.patch.object(sbteam.sbteamplan, "plan", lambda st, now: {"rows": list(rows)}, create=True)):
            p.start()
            self.addCleanup(p.stop)


class Summary(Case):
    def test_no_team_is_nothing(self):
        os.rmdir(self.dir)
        self.assertEqual(self.answer(), {"ok": True, "teams": []})
        self.assertFalse(wt.has_teams())
        for work in (None, {}, {"ok": False, "error": "no answer in time"}, {"ok": True, "teams": []}):
            self.assertEqual(wt.team_work_card(work, NAMES), "")
            self.assertEqual(wt.placements_card(work), "")

    def test_board_without_any_part(self):
        self.board({"type": "task", "text": "Schema"}, {"type": "task", "text": "Form", "to": "bob"}, {"type": "task", "text": "Pay"},
                   {"type": "task", "text": "Map"}, {"type": "claim", "task": 1, "as": "t3:0f"},
                   {"type": "blocked", "task": 3, "text": "Needs a key", "by": "bob"}, {"type": "done", "task": 4, "text": "On main"})
        t = self.team()
        self.assertEqual([(r["id"], r["group"]) for r in t["tasks"]], [(1, "active"), (3, "blocked"), (2, "ready"), (4, "done")])
        self.assertEqual((t["merge"], t["freeze"]), ({}, None))
        page = self.card()
        for said in ("Alice's agent, last update 1m ago", "Needs a key", "For Bob", "On main"):
            self.assertIn(said, page.replace("&#x27;", "'"))
        for absent in ("Merge queue", "frozen", "Tell your agent", "None"):
            self.assertNotIn(absent, page)

    def test_plan_says_what_blocks(self):
        self.board({"type": "task", "text": "Schema"}, {"type": "task", "text": "Form"}, {"type": "task", "text": "Nicer"})
        self.parts(rows=[{"id": 3, "state": "clarify", "why": "No criteria"}, {"id": 1, "state": "ready", "frees": [2]},
                         {"id": 2, "state": "blocked", "waits_for": [1, 99, "x"], "why": "waits"}, "bad", {"id": "x"}])
        page = self.card()
        self.assertIn("Waits for task 1 (Schema).", page)
        self.assertIn("1 task can start after it", page)
        self.assertIn("Something about task 3 of team tidepool", page)
        self.assertLess(page.index("task 3"), page.index("task 2"))

    def test_attempts_and_review(self):
        self.board(*[{"type": "task", "text": f"T{i}"} for i in range(1, 6)])
        a = {"stage": "build", "who": "bob/t3:1", "last": NOW - 7200}
        self.parts({1: {"attempts": [{**a, "state": "superseded"}, {**a, "state": "running", "until": NOW - 5}]},
                    2: {"attempts": [{**a, "state": "running", "until": NOW + 500}]},
                    3: {"attempts": [{**a, "state": "failed"}]}, 4: {"attempts": "?"}, 5: {"attempts": [7, {"stage": []}]}})
        with mock.patch.object(sbteam.sbteamattempt, "published", lambda k, stage="build": "c" * 40 if k["id"] == 4 else "", create=True), \
                mock.patch.object(sbteam.sbteamreview, "needed", lambda k: True, create=True), \
                mock.patch.object(sbteam.sbteamreview, "verdict", lambda k, b, t="": "failed", create=True):
            rows = {r["id"]: r for r in self.team()["tasks"]}
        self.assertEqual({i: r.get("need") for i, r in rows.items()}, {1: "uncertain", 2: None, 3: "failed", 4: "review", 5: None})
        self.assertEqual((rows[2]["group"], rows[2]["who"], rows[5]["group"]), ("active", "bob/t3:1", "ready"))

    def test_a_broken_part_hides_only_itself(self):
        self.board({"type": "task", "text": "Schema"})
        with mock.patch.object(sbteam.sbteamplan, "plan", side_effect=KeyError("x"), create=True):
            self.assertEqual(self.team()["counts"]["ready"], 1)

    def test_freeze_and_merge(self):
        self.board({"type": "task", "text": "Schema"})
        self.parts(freeze={"mode": "freeze", "why": "Demo <b>now</b>", "by": "bob", "ts": NOW - 60},
                   merge={"entries": dict(enumerate([{"state": "queued"}, {"state": "queued"}, {"state": "back"}, {"state": "landed"}, 3]))})
        page = self.card()
        self.assertIn("New work is frozen", page)
        self.assertIn("Demo &lt;b&gt;now&lt;/b&gt;", page)
        self.assertIn("Merge queue: 2 waiting, 1 returned to the agent that built it.", page)
        for odd in (None, 3, "x", [], {}, {"on": True}):
            self.assertEqual(v._merge(odd), {})

    def test_ten_tasks_and_the_rest_counted(self):
        self.board(*[{"type": "task", "text": f"T{i}"} for i in range(30)], {"type": "claim", "task": 30}, {"type": "blocked", "task": 29})
        t = self.team()
        self.assertEqual(len(t["tasks"]), 10)
        self.assertEqual([r["id"] for r in t["tasks"][:2]], [30, 29])
        self.assertIn("Not shown: 20 ready.", self.card())

    def test_old_finished_work_is_left_out(self):
        self.board({"type": "task", "text": "Old"}, {"type": "done", "task": 1, "ts": NOW - v.LATELY - 60})
        self.assertIn("No open tasks", self.card())


class Hostile(Case):
    def test_text_is_escaped_capped_and_never_in_the_sentence(self):
        bad = "</input><script>x</script>' onclick='y https://example.net \u202e\n" + "z" * 3000
        self.board({"type": "task", "text": bad}, {"type": "blocked", "task": 1, "text": bad, "as": "<i>"})
        self.parts({1: {"state": "open"}}, rows=[{"id": 1, "state": "clarify", "why": [bad]}])
        page = self.card()
        for raw in ("<script", "<i>", "' onclick", "\u202e", "<a "):
            self.assertNotIn(raw, page)
        self.assertLess(len(page), 3000)
        row = self.team()["tasks"][0]
        self.assertNotIn("script", wt.ask_agent("tidepool", row))
        self.assertLessEqual(len(row["title"]), v.TITLE)

    def test_odd_lines(self):
        self.board({"type": "task", "text": "Fine"}, "not json", "[]", '{"id":"x"}', '{"id":3,"type":"claim","task":[1]}',
                   '{"id":4,"type":"lock","path":{"a":1}}', '{"id":5,"type":"task","text":{"a":1},"ts":Infinity,"by":7}',
                   '{"id":6,"type":["task"]}', '{"id":7,"type":"claim","task":1,"ts":NaN}', "[" * 200000)
        self.assertEqual(self.team()["counts"], {"need": 0, "active": 1, "blocked": 0, "ready": 1, "done": 0})
        self.assertIn("No title", self.card())

    def test_a_pipe_or_link_as_the_board_never_waits(self):
        os.mkfifo(self.path)
        self.assertEqual(self.team(), {"team": "tidepool", "error": True})
        os.unlink(self.path)
        os.symlink("/etc/passwd", self.path)
        with mock.patch.object(sbteam, "my_teams", return_value=["tidepool"]):
            self.assertEqual(self.team(), {"team": "tidepool", "error": True})
        self.assertIn("can't be read right now", self.card({"teams": [{"team": "tidepool", "error": True}]}))

    def test_size_and_speed(self):
        long = "\u4e2d" * 3900      # six bytes a letter once it is JSON
        for n in range(8):
            os.makedirs(os.path.join(self.base, f"team{n}"), exist_ok=True)
            self.path = os.path.join(self.base, f"team{n}", sbteam.BOARD)
            self.board(*[{"type": "task", "text": long, "to": long} for _ in range(40)])
        out = self.answer()
        self.assertLessEqual(len(json.dumps(out)), v.MAX_BYTES)
        self.assertEqual(len(out["teams"]) + out["more_teams"], 8)
        self.path = os.path.join(self.dir, sbteam.BOARD)
        self.board(*[{"type": "task", "text": f"T{i}"} if i % 4 == 0 else {"type": "progress", "task": i - i % 4 + 1, "text": "on it"}
                     for i in range(20000)])
        start = time.process_time()
        v.team("tidepool", self.dir, "alice", NOW)
        self.assertLess(time.process_time() - start, 3)      # about 0.2 s; room for a slow machine


class ChecksAndPlacement(Case):
    def test_own_check_and_only_totals(self):
        snap = {"ts": NOW, "slots": 12, "holding": 12, "others": 0,
                "running": [{"uid": 2000, "pid": 1, "what": "tsc", "for_s": 9}, {"uid": 2001, "pid": 2, "what": "secret-tool", "for_s": 9}],
                "waiting": [{"uid": 2001, "pid": 3, "what": "secret-tool", "for_s": 500}, {"uid": 2000, "pid": 4, "what": "vitest", "for_s": 200}]}
        c = v.checks(snap, 2000, NOW)
        self.assertNotIn("secret", json.dumps(c))
        self.assertNotIn("2001", json.dumps(c))
        line = wt.checks_line(c)
        self.assertIn("Your check (vitest) has waited 3 min</b>: all 12 places", line)
        self.assertIn("Running: 1 of yours, 1 of other people's", line)
        self.assertIn("2 of the 12 places for checks on this machine are free", wt.checks_line({**c, "holding": 10}))
        for none in (None, [], {**snap, "ts": NOW - 90}, {**snap, "slots": 0}, {**snap, "waiting": snap["waiting"][:1]}):
            self.assertIsNone(v.checks(none, 2000, NOW))
        apart = {"ts": NOW, "slots": 12, "holding": 12, "running": 6, "waiting": 3}     # totals for all, rows only for their account
        c = v.checks(apart, 2000, NOW, {"running": [{"what": "tsc"}], "waiting": [{"what": "pytest", "for_s": 130}]})
        self.assertEqual((c["what"], c["mine"], c["running"], c["others_running"], c["others_waiting"]), ("pytest", 1, 1, 5, 2))
        self.assertIsNone(v.checks(apart, 2000, NOW, {}))
        self.assertEqual(wt.checks_line(None), "")

    def test_placements(self):
        e = {"ts": NOW - 60, "tool": "delegate_task", "title": "A <b>", "from": "birchbox", "to": "birchbox", "why": "birchbox has room"}
        log = [{**e, "ts": NOW - 9 * 86400}, {**e, "tool": "prepare"}, {**e, "asked": True}, {**e, "duplicate": True}, {**e, "to": ""},
               e, {**e, "to": "oakbox", "why": "room 9 there, 2 here", "rejected": {"elmbox": "no saved sign-in", "ashbox": "new <reason>"}}]
        rows = v.placements(log, NOW)
        self.assertEqual([r["to"] for r in rows], ["oakbox", "birchbox"])
        card = wt.placements_card({"teams": [{}], "placements": rows})
        self.assertIn("Started on <b>oakbox</b>. It had more room.", card)
        self.assertIn("Not chosen: ashbox: new &lt;reason&gt;; elmbox: no AI account signed in there.", card)
        self.assertIn("A &lt;b&gt;", card)
        self.assertEqual(wt.placements_card({"teams": [], "placements": rows}), "")


class Hooks(Case):
    def test_portal_action(self):
        self.board({"type": "task", "text": "Schema"})
        box = sbtestenv.load_box()
        out = io.StringIO()
        with redirect_stdout(out):
            box.cmd_portal(SimpleNamespace(action="team-work", key=None, arg=None))
        got = json.loads(out.getvalue())
        self.assertEqual((got["ok"], got["teams"][0]["counts"]["ready"]), (True, 1))
        self.assertIn("team-work", sbtestenv.load_admin().OWNER_PORTAL_ACTIONS)

    def test_asked_only_on_the_tabs_that_show_it(self):
        asked = []
        with mock.patch("sbwebcore.portal_call", lambda ip, who, action, **kw: asked.append(action) or {"ok": True}):
            for tab, n in (("", 1), ("home", 1), ("machines", 1), ("account", 0), ("servers", 0)):
                asked.clear()
                sbwebpages.portal_bundle("gate", {}, tab)
                self.assertEqual(asked.count("team-work"), n, tab)
            os.rmdir(self.dir)
            asked.clear()
            sbwebpages.portal_bundle("gate", {}, "home")
            self.assertNotIn("team-work", asked)


if __name__ == "__main__":
    unittest.main()
