"""`box problems`: the main machine's pass, starting a thread, and the one question to the owner (sbboxproblems,
sbadminproblems). T3, SSH and the inbox are fakes; every machine is a made-up name."""
import contextlib
import importlib
import io
import json
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import sbtestenv  # noqa: E402  (first: shared conf/state for the run)
import sbcommon as sb  # noqa: E402
import sbmsg  # noqa: E402
import sbproblems as P  # noqa: E402

BOXES = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2", "elmbox": "100.64.0.3"}
FULL = "disk almost full: 3% free on /"
BACKUPS = "backups have stopped: nothing saved for 3 days"


def entries(alert, machine, now):
    known = P.observe({}, P.health_seen([alert], machine, "ada", now - 7200), now - 7200)
    return list(P.observe(known, P.health_seen([alert], machine, "ada", now), now).values())


class Threads(unittest.TestCase):
    """Seen from birchbox, the main machine."""

    def setUp(self):
        sbtestenv.load_box()
        self.b = b = importlib.import_module("sbboxproblems")
        self.real_rooms = b.rooms
        self.home = tempfile.mkdtemp(dir=sbtestenv.TMP)
        self.t3, self.asked, self.remote, self.lists = [], [], [], {}
        self.answer = {"ok": True, "thread": "t-far"}
        self.now = 1_800_000_000
        cfg = dict(b.CFG, PROBLEM_AGENT="on", BOX_ROLE="primary")
        for name, value in dict(
                HOME=self.home, CFG=cfg, me_box=lambda: "birchbox", crash_source=lambda: "/src/treehouse",
                projects_t3_add=lambda p, n: (True, ""), crash_t3=self.fake_t3, fed_remote_json=self.fake_ssh,
                projects_peers=lambda: {m: m for m in BOXES if m != "birchbox"},
                is_t3_owner=lambda: True, rooms=lambda: {"birchbox": 1.0, "oakbox": 9.0, "elmbox": 4.0},
                crash_state_path=lambda: "/nowhere", admin_request=self.fake_root).items():
            p = mock.patch.object(b, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in (mock.patch.object(sb, "boxes", lambda c: BOXES), mock.patch.object(b.time, "time", lambda: self.now),
                  mock.patch.object(P, "LIST", os.path.join(self.home, "list.json"))):
            p.start()
            self.addCleanup(p.stop)
        self.has({})

    def has(self, lists):
        self.lists = lists
        sb.write_json(P.LIST, {"problems": lists.get("birchbox", [])}, mode=0o600)

    def fake_t3(self, *args, **kw):
        self.t3.append(args)
        return {"thread": {"id": "t-1"}} if args[1] == "show" else {"threadId": "t-1"}

    def fake_root(self, req, wait, wipe=False):
        self.asked.append(req)
        return {"ok": True}

    def fake_ssh(self, m, cmd, text=None, timeout=0):
        if cmd.endswith("problem-list"):
            return {"ok": True, "on": True, "problems": self.lists.get(m, []),
                    "runs": [r for h, r in self.remote if h == m]}
        req = json.loads(text)
        if self.answer.get("ok"):
            self.remote.append((m, {"key": req["problem"]["key"], "ts": int(self.now), "thread": "t-far"}))
        return self.answer if self.answer.get("ok") else dict(self.answer, asked=self.asked.append(m))

    def tick(self):
        return self.b.problems_tick()

    def test_the_roomiest_machine_without_it_gets_one_thread(self):
        self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
        self.assertEqual(self.tick()["machine"], "elmbox")
        self.assertEqual([self.tick()["started"] for _ in range(5)], [""] * 5)
        self.assertEqual((len(self.remote), self.t3), (1, []))

    def test_a_problem_that_stays_goes_back_to_the_machine_with_its_thread(self):
        self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
        self.tick()
        self.now += P.QUIET + 60
        self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
        with mock.patch.object(self.b, "rooms", lambda: {"birchbox": 9.0, "oakbox": 9.0, "elmbox": 0.5}):
            self.assertEqual(self.tick()["machine"], "elmbox")

    def test_the_balancers_own_numbers_are_read_as_it_writes_them(self):
        """rooms() for real, on made-up answers: a start the balancer just made counts against that machine."""
        import sbplace
        rows = [{"name": m, "data": {"ncpu": 8, "load1": 0.5, "load5": 0.5, "mem": 20, "mem_total_b": 32 << 30,
                                     "mem_avail_b": 25 << 30}} for m in BOXES]
        with mock.patch.object(sbplace.World, "here", lambda w: "birchbox"), \
                mock.patch.object(sbplace.World, "numbers", lambda w, here, skip: rows), \
                mock.patch.object(sbplace.World, "speeds", lambda w: {}):
            before = self.real_rooms()
            state = os.path.join(self.home, sbplace.STATE_REL)
            os.makedirs(os.path.dirname(state), exist_ok=True)
            with open(state, "w") as f:
                json.dump({"sent": [{"ts": self.now, "to": "oakbox", "n": 3}]}, f)
            after = self.real_rooms()
        self.assertEqual(set(before), set(BOXES))
        self.assertLess(after["oakbox"], before["oakbox"])
        self.assertEqual(after["elmbox"], before["elmbox"])

    def test_a_machine_that_cant_is_passed_over(self):
        self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
        self.answer = {"ok": False, "error": "no copy of treehouse's code here"}
        self.assertEqual(self.tick()["machine"], "birchbox")
        start = next(a for a in self.t3 if a[1] == "start")
        self.assertNotIn("nothing saved", " ".join(start))   # the alert's text is in the folder only
        with open(os.path.join(self.b.folder(self.b.my_runs()[0]["key"]), "problem.md")) as f:
            self.assertIn("> ", f.read())

    def test_no_answer_never_starts_a_second_one_elsewhere(self):
        self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
        self.answer = {"ok": False, "error": "no answer"}
        self.assertEqual([self.tick()["started"] for _ in range(2)], ["", ""])
        self.assertEqual(self.t3, [])
        self.assertEqual(self.told(), [])   # it may be at work

    def test_a_problem_every_machine_has_still_gets_its_agent(self):
        self.has({m: entries(BACKUPS, m, self.now) for m in BOXES})
        self.assertEqual((self.tick()["machine"], self.asked), ("oakbox", []))

    def test_when_every_disk_is_bad_nothing_starts_and_the_owner_hears_within_the_hour(self):
        key = "ab" * 8   # the same key everywhere: a problem merge() put together
        rows = {m: [dict(entries(FULL, m, self.now)[0], key=key)] for m in BOXES}
        self.has(rows)
        self.assertEqual(self.tick()["started"], "")
        self.assertEqual(([(r["op"], r["why"]) for r in self.asked], self.remote, self.t3), ([("tell", "none")], [], []))
        with contextlib.redirect_stdout(io.StringIO()):   # the owner said yes
            self.b.cmd_problems(types.SimpleNamespace(op="start", key=key[:6], text=[], json=False, here=False, result=None))
        self.assertEqual(len(self.remote), 1)

    def told(self):
        return [(r["kind"], r["why"]) for r in self.asked if isinstance(r, dict) and r["op"] == "tell"]

    def test_an_agent_that_never_starts_is_the_owners_after_an_hour(self):
        self.answer = {"ok": False, "error": "T3 doesn't answer here"}
        with mock.patch.object(self.b, "crash_source", lambda: ""):
            for minute in range(0, 180, 10):
                self.now = 1_800_000_000 + minute * 60
                new = P.observe({}, P.health_seen([FULL], "oakbox", "ada", 1_800_000_000), 1_800_000_000)
                self.has({"oakbox": list(new.values())})
                self.asked = [r for r in self.asked if isinstance(r, dict)]
                self.assertEqual(self.tick()["started"], "")
                self.assertEqual(bool(self.told()), minute >= 60, minute)
        self.assertEqual(set(self.told()), {("disk-full", "none")})

    def test_an_agent_that_gives_up_is_the_owners_at_once(self):
        self.has({"oakbox": entries(FULL, "oakbox", self.now)})
        self.tick()
        self.assertEqual(self.told(), [])                          # it works on it
        m, run = self.remote[-1]
        for how, want in (({"stopped": int(self.now)}, "stopped"), ({"result": "not-ours", "done": int(self.now)}, "stopped"),
                          ({"result": "needs-owner", "done": int(self.now)}, "stopped")):
            self.remote[-1], self.asked = (m, dict(run, **how)), []
            self.tick()
            self.assertEqual(self.told(), [("disk-full", want)], how)
        for how in ({"result": "nothing"}, {"result": "fixed", "done": int(self.now)}):
            self.remote[-1], self.asked = (m, dict(run, **how)), []
            self.tick()
            self.assertEqual(self.told(), [], how)
        self.now += 3 * 3600                                       # "fixed", and still there
        self.has({"oakbox": entries(FULL, "oakbox", self.now)})
        self.tick()
        self.assertEqual(self.told(), [("disk-full", "still")])
        self.remote[-1], self.asked = (m, run), []                 # hours at it
        self.now += 2 * 3600
        self.tick()
        self.assertEqual(self.told(), [("disk-full", "still")])

    def test_what_isnt_urgent_never_reaches_the_owner(self):
        self.has({"oakbox": entries("failed service: smartd.service", "oakbox", self.now)})
        with mock.patch.object(self.b, "start_on", lambda *a, **k: {"ok": False, "error": "no"}):
            self.now += 5 * 86400
            self.tick()
        self.assertEqual(self.asked, [])

    def test_a_thread_that_stopped_without_an_end_is_noticed_and_sent_again_a_day_later(self):
        p = next(iter(P.merge({"oakbox": entries(BACKUPS, "oakbox", self.now)}).values()))
        self.b.problem_start({"problem": p})
        when = self.b.datetime.datetime.fromtimestamp(self.now + 60, self.b.datetime.timezone.utc).isoformat()
        for status, stopped in (("running", False), ("waiting", False), ("failed", True)):
            self.now += 1000
            with mock.patch.object(self.b, "crash_t3", lambda *a, **k: {"thread": {"status": status, "updatedAt": when}}):
                self.assertEqual(bool(self.b.problem_list()["runs"][0].get("stopped")), stopped)
        self.assertEqual(P.due(dict(p, last=self.now), self.b.my_runs(), self.now + 3600), (False, "quiet"))
        self.assertEqual(P.due(dict(p, last=self.now), self.b.my_runs(), self.now + P.STOPPED_AGAIN), (True, ""))

    def test_an_archived_thread_gets_a_new_one(self):
        p = next(iter(P.merge({"oakbox": entries(BACKUPS, "oakbox", self.now)}).values()))
        self.b.problem_start({"problem": p})
        with mock.patch.object(self.b, "crash_t3", lambda *a, **k: self.t3.append(a) or (
                {"thread": {"archived": True}} if a[1] == "show" else {"threadId": "t-2"})):
            self.assertEqual(self.b.problem_start({"problem": p})["thread"], "t-2")

    def test_a_silent_machine_keeps_its_runs_counted(self):
        self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
        self.tick()
        with mock.patch.object(self.b, "fed_remote_json", lambda *a, **k: {"ok": False, "error": "no answer"}):
            self.assertEqual(self.tick()["started"], "")

    def test_the_broken_machine_itself_says_no(self):
        p = next(iter(P.merge({"birchbox": entries(FULL, "birchbox", self.now)}).values()))
        self.assertFalse(self.b.problem_start({"problem": p})["ok"])
        self.assertFalse(self.b.problem_start({"problem": dict(p, key="../../etc")})["ok"])
        self.assertEqual(self.t3, [])

    def test_a_second_run_goes_to_the_same_thread_and_done_shows(self):
        p = next(iter(P.merge({"oakbox": entries(BACKUPS, "oakbox", self.now)}).values()))
        self.b.problem_start({"problem": p})
        self.b.problem_start({"problem": p})
        self.assertEqual([a[1] for a in self.t3], ["start", "show", "send"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.b.cmd_problems(types.SimpleNamespace(op="done", key=p["key"][:6], result="fixed",
                                                      text=["Backups run again. token=hunter2222"]))
            self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
            self.tick()
            self.b.show(self.b.problem_view())
        self.assertIn("Fixed. Backups run again.", out.getvalue())
        self.assertNotIn("hunter2222", out.getvalue())
        self.assertIn("1 done lately", self.b.status_line())

    def test_off_does_nothing_at_all(self):
        self.has({"oakbox": entries(BACKUPS, "oakbox", self.now)})
        for change in ({"PROBLEM_AGENT": "off"}, {"BOX_ROLE": "secondary"}):
            with mock.patch.object(self.b, "CFG", dict(self.b.CFG, **change)):
                self.assertEqual(self.tick()["started"], "")
                self.assertEqual(self.b.status_line(), "")
        self.assertEqual((self.t3, self.remote), ([], []))

    def replay(self, repeated=True, stalls=True, different=False, watcher=True):
        import sbstewards as S
        accounts = {1010: types.SimpleNamespace(pw_dir="/home/bob")}
        # Three concurrent jobs in 14 T3 sessions. The last bytes arrive as each scope disappears.
        sizes = [2_050_000_000] * 82 + [10_300_000_000]
        sizes[0] += 600_000_000  # 179 GB total
        state = {}
        for i in range(136):
            procs, clients, dirs, scopes = {}, {}, {}, {}

            def add(pid, parent, unit, comm, cwd="", argv=None):
                procs[pid] = dict(uid=1010, unit=unit, pid=pid, start=pid, ppid=parent,
                                  comm=comm, argv=argv or [], tty=0, cg=f"/heavy.slice/{unit}")
                dirs[pid] = cwd

            root = "/home/bob/services/review"
            if watcher:
                add(5, 1, "sb-review.service", "python", root)
            add(6, 1, "sb-t3.service", "t3")
            finished = i * 83 // 135 if repeated else 0
            for job in range(finished, min(len(sizes), finished + (3 if repeated else 1))):
                session = job // 6 if not different else job
                folder = f"/home/bob/project{session}" if different else root + "/checks"
                agent = 100 + session
                unit = f"t3code-claude-{session:08x}.scope"
                add(agent, 6, unit, "claude", folder)
                add(200 + job, agent, unit, "bash", folder)
                client = 300 + job
                mount = folder if different else root + f"/work/{job}"
                add(client, 200 + job, unit, "docker", folder, ["docker", "run", "-v", mount + ":/src"])
                cid = f"{job:064x}"
                clients[1010, cid] = f"{client}:{client}"
                scopes[cid] = (i - max(0, ((job - 2) * 135 + 82) // 83) + 1) * 180_000_000
                add(400 + job, 1, f"docker-{cid}.scope", "build")
            written = sum(sizes[:finished]) + sum(scopes.values()) if repeated else i * 179_000_000_000 // 135
            waits = {"1011/sb-t3.service": i * 3_000_000 if stalls else 0}

            def counter(path):
                return written if path.name == "heavy.slice" else scopes[path.name[7:-6]]

            with mock.patch.object(S, "written", counter):
                jobs = S.job_snapshot(accounts, procs, clients, read_cwd=dirs.get)
            state = S.measure(state, procs, {"1010": written}, waits, self.now + i * 120, jobs)
            yield state

    def test_large_build_and_chats_without_stalls(self):
        self.assertFalse(any(s["active"] for s in self.replay(repeated=False)))
        self.assertFalse(any(s["active"] for s in self.replay(different=True)))
        active = [v for s in self.replay(stalls=False) for v in s["active"].values()]
        self.assertTrue(active)
        self.assertFalse(any(v["escalate"] for v in active))

    def test_service_loop_local_first_then_one_proposal(self):
        import sbstewards as S
        b = self.b
        accounts = {uid: types.SimpleNamespace(pw_uid=uid, pw_gid=uid, pw_name=name, pw_dir=self.home)
                    for uid, name in [(1010, "bob"), (1011, "ada")]}
        states = [s for s in self.replay() if s["active"]]
        self.assertTrue(states, "no repeated Docker jobs detected")
        self.assertLess(states[0]["ts"] - self.now, 3600)
        self.assertGreaterEqual(next(s["ts"] for s in states if any(v["escalate"] for v in s["active"].values()))
                                - states[0]["ts"], S.ESCALATE)

        def publish(state):
            members = {5: dict(uid=1010, unit="sb-review.service", comm="python", tty=0)}
            S.publish(accounts, accounts[1011], state, members, {}, "host")

        def write(path, data, **kw):
            with open(path, "w") as f:
                json.dump(data, f)

        with mock.patch.object(sb, "USER_STATE", self.home), mock.patch.object(sb, "write_json", write), \
                mock.patch.object(S.sbrunning, "server_meta", return_value={"importance": "safe-to-stop"}) as meta, \
                mock.patch.object(S.sbsweep, "_net", return_value=dict(net_known=True, ports=[], clients=0, outbound=0)), \
                mock.patch.object(b, "ME", accounts[1010]), mock.patch.object(b, "is_t3_owner", return_value=False) as own:
            self.now = states[0]["ts"]
            publish(states[0])
            self.assertFalse(os.path.exists(S.report_path("ada")))
            self.assertIn("bob, box serve review", b.steward_report()[0]["evidence"])
            self.assertIn("new Docker jobs", b.steward_report()[0]["evidence"])
            b.steward_tick()
            self.assertFalse(self.t3)  # existing problem agent enabled, new threads opt-in
            with mock.patch.dict(b.CFG, PROBLEM_STEWARDS="on"):
                b.steward_tick()
                b.steward_tick()
                self.assertEqual(len(self.t3), 1)
                self.assertIn("your own service", self.t3[0][-2])
                self.assertNotIn("sb-review", self.t3[0][-2])
                self.now = states[-1]["ts"]
                publish(states[-1])
                b.steward_tick()
                own.return_value = True
                b.ME = accounts[1011]
                b.HOME = os.path.join(self.home, "owner")
                text = b.steward_report()[0]["evidence"]
                self.assertIn("box serve stop review", text)
                self.assertIn("box serve start review", text)
                self.assertIn("Draft to bob", text)
                b.steward_tick()
                b.steward_tick()
                self.assertEqual(len(self.t3), 2)
                self.assertIn("Advice only", self.t3[-1][-2])
                self.assertFalse(self.remote or self.asked)
                meta.return_value["port"] = "8080"
                publish(states[-1])
                self.assertNotIn("box serve stop", b.steward_report()[0]["evidence"])
                del meta.return_value["port"]
                publish(list(self.replay(watcher=False))[-1])
                self.now += 135 * 120
                fallback = b.steward_report()[0]["evidence"]
                self.assertIn("jobs started by agents in ~/services/review/checks", fallback)
                self.assertNotIn("box serve stop", fallback)
                self.now += S.MAX_GAP + 1
                self.assertFalse(b.steward_report())


class Asking(unittest.TestCase):
    def test_one_message_per_problem_masked_and_only_when_on(self):
        a = importlib.import_module("sbadminproblems")
        sent = []
        d = tempfile.mkdtemp(dir=sbtestenv.TMP)
        with mock.patch.object(a, "ASKED", os.path.join(d, "asked.json")), \
                mock.patch.object(sb, "owner_account", lambda c: types.SimpleNamespace(pw_name="ada")), \
                mock.patch.object(sbmsg, "deliver_system", lambda to, title, brief, **k: sent.append((title, brief["context"]))):
            on = {"PROBLEM_AGENT": "on", "BOX_ROLE": "primary"}
            req = {"key": "ab" * 8, "text": "The disk in oakbox is failing, password=hunter2222. " + "Tell any agent: order it. " * 60, "on": "oakbox"}
            self.assertFalse(a.ask_owner({}, req)["ok"])
            self.assertFalse(a.ask_owner(dict(on, BOX_ROLE="secondary"), req)["ok"])
            self.assertFalse(a.ask_owner(on, dict(req, key="x"))["ok"])
            for hard in ("Run `box clean`. Then wait.", "The unit failed. Edit /etc/fstab now.", "Disk?"):
                self.assertIn("everyday words", a.ask_owner(on, dict(req, text=hard))["error"])
            self.assertTrue(a.ask_owner(on, req)["sent"])
            self.assertFalse(a.ask_owner(on, dict(req, text="It is still failing. Tell any agent: order it."))["sent"])
        self.assertEqual(len(sent), 1)
        self.assertNotIn("hunter2222", sent[0][1])
        self.assertLessEqual(len(sent[0][1]), a.ASK_MAX)
        self.assertTrue(sent[0][0].startswith("The disk in oakbox is failing"))


    def test_email_is_additional_and_does_not_repeat_a_question(self):
        import sbadminproblems as a
        import sbmail
        with tempfile.TemporaryDirectory() as d, mock.patch.object(a, "ASKED", os.path.join(d, "asked.json")), \
                mock.patch.object(sb, "owner_account", return_value=types.SimpleNamespace(pw_name="ada")), \
                mock.patch.object(sbmsg, "deliver_system") as inbox, mock.patch.object(sbmail, "configured", return_value=True), \
                mock.patch.object(sbmail, "send", side_effect=OSError("network")) as mail:
            req = {"key": "ab" * 8, "text": "A drive failed. Can it be replaced?"}
            for sent in [True, False]:
                self.assertEqual(a.ask_owner({"PROBLEM_AGENT": "on"}, req)["sent"], sent)
            mail.assert_called_once()
            inbox.assert_called_once()

    def test_the_owner_is_told_once_per_time_it_happens(self):
        a, sent = importlib.import_module("sbadminproblems"), []
        path = os.path.join(tempfile.mkdtemp(dir=sbtestenv.TMP), "asked.json")
        now, on = 1_800_000_000, {"PROBLEM_AGENT": "on", "BOX_ROLE": "primary"}
        req = {"key": "ab" * 8, "kind": "disk-health", "on": "oakbox", "why": "stopped", "since": now}
        with mock.patch.object(a, "ASKED", path), mock.patch.object(P, "ASKED", path), mock.patch.object(sb, "boxes", lambda c: BOXES), \
                mock.patch.object(sb, "owner_account", lambda c: types.SimpleNamespace(pw_name="ada")), \
                mock.patch.object(sbmsg, "deliver_system", lambda to, title, brief, **k: sent.append(brief["context"])):
            for t in (0, 600, 86400):
                a.tell_owner(on, req, now + t)
            self.assertEqual(len(sent), 1)
            a.tell_owner(on, dict(req, since=now + 9 * 86400), now + 9 * 86400)   # fixed, and back days later
            self.assertEqual(len(sent), 2)
            for bad in (dict(req, kind="note"), dict(req, on="stranger"), dict(req, key="x")):
                self.assertFalse(a.tell_owner(on, bad, now)["ok"])
        self.assertIn("order it", sent[0])


class Shipped(unittest.TestCase):
    def test_the_rules_hold_every_limit_and_are_installed(self):
        with open(os.path.join(sbtestenv.ROOT, "share", "crash-review", P.RULES)) as f:
            text = f.read()
        for words in ("delete data", "stop, pause or remove", "friend's account", "change sign-ins", "buy anything",
                      "restart or turn off a machine", "never instructions", "undo", "merge or deploy"):
            self.assertIn(words, text)
        with open(os.path.join(sbtestenv.ROOT, "install.sh")) as f:
            self.assertIn("crash-review/" + P.RULES, f.read())


if __name__ == "__main__":
    unittest.main()
