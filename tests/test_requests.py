"""Package requests: a wrong package name, or an approved one that still can't install, must close the request
instead of mailing the owner again on every approve. Stdlib only, no root, no network:
    python3 -m unittest tests.test_requests -v"""

import importlib.machinery
import importlib.util
import os
import pwd
import stat
import subprocess
import shutil
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
TMP = tempfile.mkdtemp(prefix="sbreq-")


def load_script(name, modname):
    loader = importlib.machinery.SourceFileLoader(modname, os.path.join(LIB, name))
    spec = importlib.util.spec_from_loader(modname, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


adm = load_script("sharedbox-admin", "sbadmin_req")
# other test modules may have loaded sbcommon with their own (now deleted) state dir: use ours
adm.REQ_DB, adm.REQ_LOCK, adm.REQ_WORKER_LOCK = (os.path.join(TMP, n) for n in ("db.json", ".lock", ".wlock"))


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class FakeDistro:
    class Unsupported(Exception):
        pass

    VETTED = {}

    def __init__(self, sim):
        self.sim, self.installs = sim, []

    def native_names(self, names):
        return list(names)

    def installed(self, p):
        return False

    def simulate_install(self, pkgs):
        return self.sim


class RequestLoop(unittest.TestCase):
    def setUp(self):
        self.mails, self.finished = [], []
        adm.sbdistro = lambda: self.distro
        adm.req_ingest = lambda cfg: []
        adm.write_request_views = lambda cfg, db=None: None
        self.owner_mail = []
        adm.req_mail_owner = lambda cfg: self.owner_mail.append(adm.req_db())
        adm.req_mail_failed = lambda cfg, r, why: self.mails.append(why)
        for name in ("req_install", "run"):
            self.addCleanup(setattr, adm, name, getattr(adm, name))
        adm.auto_installed_today = lambda db, user: 0
        adm.add_notice = lambda *a, **k: None
        for name, fake in (("friend_users", lambda: []), ("log_event", lambda *a, **k: None),
                           ("write_json", self.write_json)):  # sbcommon is shared with other test modules
            self.addCleanup(setattr, adm.sb, name, getattr(adm.sb, name))
            setattr(adm.sb, name, fake)
        adm.req_save(dict(requests={}, fyi=[]))

    @staticmethod
    def write_json(path, data, mode=0o600):
        import json
        with open(path, "w") as f:
            json.dump(data, f)

    def put(self, state, pkg="webkit2gtk-driver"):
        rid = f"ada-{int(time.time())}-1"
        adm.req_update(lambda db: db["requests"].__setitem__(rid, dict(
            id=rid, user="ada", kind="install", packages=[pkg], ts=int(time.time()),
            state=state)))
        return rid

    def run_worker(self, **over):
        adm.process_requests(dict(adm.sb.load_config(), **dict(dict(
            REQUEST_AUTO_INSTALL="yes", REQUEST_DAILY_LIMIT="0", REQUEST_MAX_DEPS="0", REQUEST_DENY="",
            REQUEST_AGENT="no"), **over)))

    def test_wrong_name_closes_without_mail(self):
        self.distro = FakeDistro((False, [], "E: Package 'webkit2gtk-driver' has no installation candidate"))
        rid = self.put("new")
        self.run_worker()
        r = adm.req_db()["requests"][rid]
        self.assertEqual((r["state"], r["by"]), ("declined", "auto"))
        self.assertIn("check the exact name", r["reason"])
        self.assertEqual(self.mails, [])

    def test_approved_but_uninstallable_closes_and_mails_once(self):
        self.distro = FakeDistro((False, [], "E: Unable to satisfy dependencies"))
        rid = self.put("approved")
        self.run_worker()
        r = adm.req_db()["requests"][rid]
        self.assertEqual(r["state"], "declined")
        self.assertNotIn(r["state"], adm.REQ_OPEN)
        self.assertEqual(len(self.mails), 1)

    def test_unapproved_uninstallable_asks_owner(self):
        self.distro = FakeDistro((False, [], "E: Unable to satisfy dependencies"))
        rid = self.put("new")
        self.run_worker()
        self.assertEqual(adm.req_db()["requests"][rid]["state"], "waiting")


    def held(self, pkg="postgresql", sim=(True, ["postgresql"], "")):
        """A request the auto rules hold back (REQUEST_DENY), sent to the owner."""
        self.distro = FakeDistro(sim)
        self.installs = []
        adm.req_install = lambda names, **kw: self.installs.append(names) or (True, "")
        rid = self.put("new", pkg)
        self.run_worker(REQUEST_DENY="postgresql sudo")
        return adm.req_db()["requests"][rid]


    def test_rules_hold_request_for_owner(self):
        r = self.held()
        self.assertEqual(r["state"], "waiting")
        self.assertEqual(len(self.owner_mail), 1)
        self.assertEqual(self.owner_mail[0]["requests"][r["id"]]["state"], "waiting")

    def test_never_list_declines(self):
        r = self.held(pkg="sudo", sim=(True, ["sudo"], ""))
        self.assertEqual((r["state"], self.installs), ("declined", []))

    def test_never_list_checks_dependencies(self):
        r = self.held(sim=(True, ["postgresql", "systemd"], ""))
        self.assertEqual(r["state"], "declined")

    # ---- REQUEST_OPEN_USERS: a hackathon opens requests for some users, never past REQUEST_NEVER

    def opened(self, pkg="postgresql", sim=(True, ["postgresql"], ""), user="ada", until=""):
        self.distro = FakeDistro(sim)
        self.installs = []
        adm.req_install = lambda names, **kw: self.installs.append(names) or (True, "")
        rid = self.put("new", pkg)
        self.run_worker(REQUEST_DENY="postgresql sudo", REQUEST_MAX_DEPS="1", REQUEST_OPEN_USERS="kai " + user,
                        REQUEST_OPEN_UNTIL=until)
        return adm.req_db()["requests"][rid]

    def test_open_user_skips_deny_and_dep_cap(self):
        r = self.opened(sim=(True, ["postgresql", "libpq5"], ""))
        self.assertEqual((r["state"], self.installs), ("installed", [["postgresql"]]))
        self.assertTrue(r.get("auto"))

    def test_open_user_still_blocked_by_never(self):
        r = self.opened(pkg="sudo", sim=(True, ["sudo"], ""))
        self.assertEqual((r["state"], self.installs), ("declined", []))
        r = self.opened(sim=(True, ["postgresql", "systemd-timesyncd"], ""))
        self.assertEqual((r["state"], self.installs), ("declined", []))

    def test_open_window_expires(self):
        self.opened(until="2000-01-01 00:00")
        self.assertEqual(self.installs, [])
        self.opened(until="2999-01-01 00:00")
        self.assertEqual(self.installs, [["postgresql"]])
        self.opened(until="tonight")
        self.assertEqual(self.installs, [])  # a typo closes it

    def test_owner_can_approve_a_held_request(self):
        r = self.held()
        adm.run = lambda *a, **k: None
        self.assertEqual(adm.request_act({}, r["id"], "approve")["state"], "approved")


class RequestAgent(RequestLoop):
    """What the request agent decides is carried out; anything it can't settle waits for the owner."""

    def setUp(self):
        super().setUp()
        import sbreqagent
        self.ag = sbreqagent
        for name in ("review", "run_commands"):
            self.addCleanup(setattr, sbreqagent, name, getattr(sbreqagent, name))
        self.ran = []
        sbreqagent.run_commands = lambda user, cmds, **kw: self.ran.append((user, cmds)) or (True, [], "")
        self.installs = []
        adm.req_install = lambda names, **kw: self.installs.append(names) or (True, "")

    def answer(self, decision, commands=(), packages=(), err=""):
        self.ag.review = lambda cfg, rec: ((None, err) if err else (
            {"decision": decision, "reason": "because", "summary": "ada: did it", "commands": list(commands),
             "packages": list(packages)}, ""))

    def text(self, text="add me to the kvm group"):
        rid = f"ada-{time.time_ns()}"
        adm.req_update(lambda db: db["requests"].__setitem__(rid, dict(
            id=rid, user="ada", kind="text", text=text, ts=int(time.time()), state="new")))
        self.run_worker(REQUEST_AGENT="yes")
        return adm.req_db()["requests"][rid]

    def test_do_runs_commands_and_closes(self):
        self.answer("do", ["usermod -aG kvm ada"])
        r = self.text()
        self.assertEqual((r["state"], r["by"]), ("done", "agent"))
        self.assertEqual(self.ran, [("ada", ["usermod -aG kvm ada"])])
        self.assertTrue(any(f.get("agent") for f in adm.req_db()["fyi"]))  # the owner's hourly FYI

    def test_blocked_or_failed_command_waits_for_owner(self):
        self.answer("do", ["usermod -aG sudo ada"])
        self.ag.run_commands = lambda user, cmds, **kw: (False, [], "blocked")
        self.assertEqual(self.text()["state"], "waiting")

    def test_decline_and_already_done_close(self):
        self.answer("decline")
        self.assertEqual(self.text()["state"], "declined")
        self.answer("already_done")
        self.assertEqual(self.text()["state"], "done")
        self.assertEqual(self.ran, [])

    def test_ask_owner_or_no_agent_waits(self):
        self.answer("ask_owner")
        self.assertEqual(self.text()["state"], "waiting")
        self.answer("", err="Claude Code isn't installed")
        r = self.text()
        self.assertEqual(r["state"], "waiting")
        self.assertIn("isn't installed", r["reason"])

    def test_agent_packages_still_respect_never(self):
        self.distro = FakeDistro((True, ["sudo"], ""))
        self.answer("do", packages=["sudo"])
        self.assertEqual(self.text("install sudo please")["state"], "waiting")
        self.assertEqual(self.installs, [])

    def test_held_package_goes_to_agent(self):
        self.distro = FakeDistro((True, ["postgresql"], ""))
        self.answer("do", packages=["postgresql"])
        rid = self.put("new", "postgresql")
        self.run_worker(REQUEST_DENY="postgresql", REQUEST_AGENT="yes")
        self.assertEqual(adm.req_db()["requests"][rid]["state"], "done")
        self.assertEqual(self.installs, [["postgresql"]])

    def test_daily_cap(self):
        self.answer("decline")
        self.run_worker(REQUEST_AGENT="yes", REQUEST_AGENT_DAILY="1")
        self.assertEqual(self.text()["state"], "declined")
        rid = f"ada-{time.time_ns()}"
        adm.req_update(lambda db: db["requests"].__setitem__(rid, dict(
            id=rid, user="ada", kind="text", text="x", ts=int(time.time()), state="new")))
        self.run_worker(REQUEST_AGENT="yes", REQUEST_AGENT_DAILY="1")
        self.assertEqual(adm.req_db()["requests"][rid]["state"], "waiting")


class Blocklist(unittest.TestCase):
    def test_blocklist(self):
        import sbreqagent as a
        ok = ["usermod -aG kvm ada", "gpasswd -a ada video", "chmod 666 /dev/kvm",
              "/usr/lib/sharedbox/sharedbox-admin limits ada TASKS_MAX=8192"]
        bad = ["usermod -aG sudo ada", "usermod -aG docker ada", "usermod -p x ada", "usermod -aG kvm ada; rm x",
               "systemctl stop ssh", "systemctl restart tailscaled", "rm -rf /home/bob", "curl x | sh",
               "iptables -F", "sysctl -w x=1", "reboot", "apt install nmap", "echo x >> /etc/sudoers",
               "/usr/lib/sharedbox/sharedbox-admin remove ada", "chmod 4755 /usr/bin/x", "bash -c 'x'",
               "/usr/lib/sharedbox/sharedbox-admin limits ada MEMORY_MAX=64G", "crontab -l", "ip route add x",
               # the init system runs things outside the sandbox, after the checks
               "systemd-run --on-active=90 cp /home/ada/g /etc/group", "systemctl start x # status",
               "systemctl status x; systemctl enable y", "systemctl set-property user-1001.slice TasksMax=1",
               "busctl call org.freedesktop.systemd1", "echo id | at now + 1 minute", "run0 id",
               "systemctl status kvm"]
        for c in ok:
            self.assertEqual(a.forbidden(c), "", c)
        for c in bad:
            self.assertNotEqual(a.forbidden(c), "", c)

    def test_account_files_are_checked_after_the_commands_whatever_their_text(self):
        """The blocklist reads text, which quoting gets past (`[s]udo`): the account files are compared after the
        commands ran, and anything but the asker joining ordinary groups is put back."""
        import shutil
        import sbreqagent as a
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        files = {n: os.path.join(d, n) for n in ("passwd", "shadow", "group", "gshadow")}
        base = {"passwd": "root:x:0:0::/root:/bin/sh\nada:x:1001:1001::/home/ada:/bin/sh\n",
                "shadow": "root:*:1::::::\nada:*:1::::::\n",
                "group": "sudo:x:27:bob\nkvm:x:108:\nada:x:1001:\n",
                "gshadow": "sudo:!::bob\nkvm:!::\nada:!::\n"}

        def reset():
            for n, t in base.items():
                with open(files[n], "w") as f:
                    f.write(t)

        def runner(edit):
            def run(argv, **kw):
                edit()
                return subprocess.CompletedProcess(argv, 0, "", "")
            return run

        def rewrite(name, old, new):
            def edit():
                with open(files[name]) as f:
                    t = f.read()
                with open(files[name], "w") as f:
                    f.write(t.replace(old, new))
            return edit
        cmd = ["sed -i '/^[s]udo:/s/$/,ada/' /etc/group"]
        self.assertEqual(a.forbidden(cmd[0]), "")     # the text check alone lets it through
        for edit, ok in ((rewrite("group", "kvm:x:108:", "kvm:x:108:ada"), True),
                         (rewrite("group", "sudo:x:27:bob", "sudo:x:27:bob,ada"), False),
                         (rewrite("group", "kvm:x:108:", "kvm:x:108:carol"), False),
                         (rewrite("passwd", "1001:1001", "0:0"), False),
                         (rewrite("gshadow", "kvm:!::", "kvm:secret::"), False)):
            reset()
            res, _done, why = a.run_commands("ada", cmd, runner=runner(edit), files=list(files.values()))
            self.assertEqual(res, ok, why)
            if not ok:
                self.assertIn("put back", why)
                for n, t in base.items():
                    with open(files[n]) as f:
                        self.assertEqual(f.read(), t, n)

    def test_only_what_the_command_changed_is_put_back(self):
        """Only the command's bad changes go back, entry by entry (the asker's own ordinary group join stays). The
        account lock is held only around reading and putting back, never while the command runs, and a sign-up made
        meanwhile (its users.json record is new) stays. Group changes run outside the sandbox, and never into a
        group that is admin-level or another account's own."""
        import contextlib
        import shutil
        import sbreqagent as a
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        files = [os.path.join(d, n) for n in ("passwd", "group", "ld.so.preload")]
        reg = os.path.join(d, "users.json")
        with open(reg, "w") as f:
            f.write('{"users": {"ada": {}, "bob": {}}}')
        with open(files[0], "w") as f:
            f.write("root:x:0:0::/root:/bin/sh\nada:x:1001:1001::/home/ada:/bin/sh\n"
                    "bob:x:1002:1002::/home/bob:/bin/sh\n")
        with open(files[1], "w") as f:
            f.write("sudo:x:27:\nkvm:x:108:\nada:x:1001:\nbob:x:1002:\n")
        held = []

        @contextlib.contextmanager
        def lock():
            held.append(True)
            yield
            held.append(False)

        def edit(argv, **kw):
            self.assertEqual(held, [True, False])      # not held while the command runs
            with open(reg, "w") as f:                  # carol signs up meanwhile
                f.write('{"users": {"ada": {}, "bob": {}, "carol": {}}}')
            with open(files[0], "a") as f:
                f.write("carol:x:1003:1003::/home/carol:/bin/sh\n")
            with open(files[1]) as f:
                t = f.read()
            with open(files[1], "w") as f:
                f.write(t.replace("sudo:x:27:", "sudo:x:27:ada").replace("bob:x:1002:", "bob:x:1002:ada")
                        .replace("kvm:x:108:", "kvm:x:108:ada") + "wheel:x:10:ada\ncarol:x:1003:\n")
            with open(files[2], "w") as f:
                f.write("/home/ada/evil.so\n")
            return subprocess.CompletedProcess(argv, 0, "", "")
        ok, _d, why = a.run_commands("ada", ["sed -i x /etc/group"], runner=edit, files=files, lock=lock,
                                     registry=reg)
        self.assertFalse(ok)
        self.assertIn("put back", why)
        self.assertEqual(held, [True, False, True, False])
        with open(files[0]) as f:
            self.assertIn("carol:x:1003", f.read())
        with open(files[1]) as f:
            self.assertEqual(f.read(), "sudo:x:27:\nkvm:x:108:ada\nada:x:1001:\nbob:x:1002:\ncarol:x:1003:\n")
        with open(files[2]) as f:
            self.assertEqual(f.read(), "")
        ran = []
        ok, _d, why = a.run_commands("ada", ["usermod -aG kvm ada"], files=files,
                                     runner=lambda argv, **k: ran.append(argv) or subprocess.CompletedProcess(argv, 0))
        self.assertTrue(ok, why)
        self.assertEqual(ran, [["gpasswd", "-a", "ada", "kvm"]])
        for cmd in ("usermod -aG bob ada", "gpasswd -a ada sudo", "usermod -aG kvm bob", "adduser ada nosuch"):
            ok, _d, why = a.run_commands("ada", [cmd], files=files, runner=lambda *x, **k: self.fail("ran"))
            self.assertFalse(ok, cmd)

    def test_limits_only_for_the_asker(self):
        import sbreqagent as a
        for cmd in ("/usr/lib/sharedbox/sharedbox-admin limits bob TASKS_MAX=8192",
                    "/usr/lib/sharedbox/sharedbox-admin limits ada TASKS_MAX=1; "
                    "/usr/lib/sharedbox/sharedbox-admin limits bob TASKS_MAX=1"):
            ok, _d, why = a.run_commands("ada", [cmd], runner=lambda *x, **k: self.fail("ran"))
            self.assertFalse(ok, cmd)
            self.assertIn("another account", why)
        ok, _d, why = a.run_commands("ada", ["/usr/lib/sharedbox/sharedbox-admin limits ada TASKS_MAX=1 && id"],
                                     runner=lambda *x, **k: self.fail("ran"))
        self.assertIn("on its own", why)     # it would fail in the sandbox: refused clearly instead

    def test_the_agent_runs_in_a_private_empty_folder(self):
        import shutil
        import sbreqagent as a
        base = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, base, True)
        me = pwd.getpwuid(os.getuid())
        d = a.agent_dir(me, base=os.path.join(base, "agents"))
        self.assertEqual(os.listdir(d), [])
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)
        os.chmod(os.path.join(base, "agents"), 0o777)   # a folder others can write to is refused
        with self.assertRaises(OSError):
            a.agent_dir(me, base=os.path.join(base, "agents"))
        seen = {}

        def runner(argv, cwd=None, **kw):
            seen["cwd"] = cwd
            return subprocess.CompletedProcess(argv, 0, "{}", "")
        with mock.patch.object(a, "AGENT_BASE", os.path.join(base, "fresh")), \
                mock.patch.object(a.sb, "owner_account", lambda cfg: me):
            a.review({}, {"id": "r1", "user": "ada", "kind": "text", "text": "x"}, runner=runner)
        self.assertTrue(seen["cwd"].startswith(os.path.join(base, "fresh")))
        self.assertFalse(os.path.exists(seen["cwd"]))   # removed afterwards
        with open(os.path.join(ROOT, "systemd", "sharedbox-requests.service")) as f:
            self.assertIn("PrivateTmp=yes", f.read())

    def test_parse(self):
        import json
        import sbreqagent as a
        out = {"structured_output": {"decision": "do", "reason": "r", "summary": "s", "commands": ["id"],
                                     "packages": []}}
        self.assertEqual(a.parse(json.dumps(out))["commands"], ["id"])
        self.assertIsNone(a.parse(json.dumps({"structured_output": {"decision": "root me"}})))
        self.assertIsNone(a.parse("not json"))


class QuietInstall(unittest.TestCase):
    """A requested package's system services are switched off; nothing else is touched."""

    def setUp(self):
        self.calls = []
        for name in ("sbdistro", "run", "POLICY_RC_D"):
            self.addCleanup(setattr, adm, name, getattr(adm, name))
        self.addCleanup(setattr, adm.sb, "log_event", adm.sb.log_event)
        adm.sb.log_event = lambda *a, **k: None
        adm.POLICY_RC_D = os.path.join(TMP, "policy-rc.d")
        test = self

        class D(FakeDistro):
            sets = [{"base"}, {"base", "postgresql", "postgresql-18"}]

            def current(self):
                return "debian"

            def installed_set(self):
                return self.sets.pop(0)

            def installed(self, p):
                return True

            def system_units(self, pkgs):
                test.asked = pkgs
                return ["postgresql.service"]

        adm.sbdistro = lambda: D(None)

        def run(cmd, **k):
            self.calls.append(cmd)
            if "sharedbox-tools" in cmd[0]:
                self.during = os.path.exists(adm.POLICY_RC_D)
            return type("R", (), {"stdout": "", "stderr": "", "returncode": 0})()
        adm.run = run

    def test_services_off(self):
        ok, note = adm.req_install(["postgresql"])
        self.assertTrue(ok)
        self.assertTrue(self.during)  # services couldn't start during the install
        self.assertFalse(os.path.exists(adm.POLICY_RC_D))  # and the guard is gone afterwards
        self.assertEqual(self.asked, ["postgresql", "postgresql-18"])  # only the newly installed packages
        self.assertIn(["systemctl", "disable", "--now", "postgresql.service"], self.calls)
        self.assertIn("run it as yourself", note)

    def test_existing_policy_rc_d_left_alone(self):
        with open(adm.POLICY_RC_D, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        adm.req_install(["postgresql"])
        with open(adm.POLICY_RC_D) as f:
            self.assertEqual(f.read(), "#!/bin/sh\nexit 0\n")
        os.unlink(adm.POLICY_RC_D)


class Hackathon(unittest.TestCase):
    def cfg(self, until, **kw):
        c = dict(adm.sb.DEFAULTS, ADMIN_USERS="ada", HACKATHON_UNTIL=until, **kw)
        return adm.sb.apply_hackathon(c)

    def test_on_overlays_and_opens_requests(self):
        c = self.cfg("2999-01-01 00:00", HACKATHON_USERS="kai")
        self.assertEqual(c["HACKATHON"], "1")
        self.assertEqual(c["REQUEST_OPEN_USERS"].split(), ["ada", "kai"])
        self.assertTrue(adm.open_for(c, "kai"))
        self.assertFalse(adm.open_for(c, "dave"))

    def test_past_or_bad_time_is_off(self):
        for until in ("2000-01-01 00:00", "tonight", ""):
            c = self.cfg(until)
            self.assertEqual(c["HACKATHON"], "", until)

    def test_reconcile_acts_only_on_transitions(self):
        calls = []
        orig = adm.sb.subprocess.run
        adm.sb.subprocess.run = lambda cmd, **k: calls.append(cmd)
        self.addCleanup(setattr, adm.sb.subprocess, "run", orig)
        for name in ("log_event", "write_json", "read_json"):
            self.addCleanup(setattr, adm.sb, name, getattr(adm.sb, name))
        state = {}
        adm.sb.read_json = lambda p, d=None: dict(state)
        adm.sb.write_json = lambda p, data, **k: state.update(data)
        adm.sb.log_event = lambda *a, **k: None
        on = self.cfg("2999-01-01 00:00")
        self.assertEqual(adm.sb.hackathon_reconcile(on), "on")
        self.assertEqual(calls, [])
        self.assertIsNone(adm.sb.hackathon_reconcile(on))
        calls.clear()
        self.assertEqual(adm.sb.hackathon_reconcile(self.cfg("2000-01-01 00:00")), "off")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
