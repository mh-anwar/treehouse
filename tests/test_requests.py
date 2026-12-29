"""Package requests: a wrong package name, or an approved one that still can't install, must close the request
instead of mailing the owner again on every approve. Stdlib only, no root, no network:
    python3 -m unittest tests.test_requests -v"""

import json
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


adm = sbtestenv.load_admin()
REQ_INGEST = adm.req_ingest  # RequestLoop replaces it
REQ_MAIL_OWNER = adm.req_mail_owner  # this one too
# other test modules may have loaded sbcommon with their own (now deleted) state dir: use ours
adm.REQ_DB, adm.REQ_LOCK, adm.REQ_WORKER_LOCK = (os.path.join(TMP, n) for n in ("db.json", ".lock", ".wlock"))


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


def nixpkgs(*known):
    """adm.run for `nix eval nixpkgs#NAME.name`: succeeds for these names only."""
    def run(cmd, **k):
        ok = "eval" not in cmd or cmd[-1].removeprefix("nixpkgs#").removesuffix(".name") in known
        return type("R", (), {"stdout": "", "stderr": "", "returncode": 0 if ok else 1})()
    return run


class RequestLoop(unittest.TestCase):
    def setUp(self):
        self.mails, self.finished = [], []
        adm.req_ingest = lambda cfg: []
        adm.write_request_views = lambda cfg, db=None: None
        self.owner_mail = []
        adm.req_mail_owner = lambda cfg: self.owner_mail.append(adm.req_db())
        adm.req_mail_failed = lambda cfg, r, why: self.mails.append(why)
        for name in ("req_install", "run"):
            self.addCleanup(setattr, adm, name, getattr(adm, name))
        adm.run = nixpkgs("postgresql", "sudo", "webkit2gtk-driver")
        self.installs, self.install_result = [], (True, "")
        adm.req_install = lambda names, user: self.installs.append((names, user)) or self.install_result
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
            REQUEST_AGENT="no"), **over)))

    def test_a_package_goes_into_the_askers_own_profile(self):
        rid = self.put("new", "postgresql")
        self.run_worker()
        r = adm.req_db()["requests"][rid]
        self.assertEqual((r["state"], r["auto"], self.installs), ("installed", True, [(["postgresql"], "ada")]))

    def test_a_request_from_weeks_ago_is_listed_but_not_sent(self):
        import sbmail
        sent = []
        old, new = self.put("waiting", "sudo"), "bob-2"
        adm.req_update(lambda db: db["requests"].update({
            old: dict(db["requests"][old], ts=int(time.time()) - 23 * 86400),
            new: dict(db["requests"][old], id=new, user="bob", packages=["postgresql"], ts=int(time.time()))}))
        with mock.patch.object(sbmail, "configured", lambda cfg: True), \
                mock.patch.object(sbmail, "send", lambda cfg, subject, body, **k: sent.append(body)):
            REQ_MAIL_OWNER(adm.sb.load_config())
            REQ_MAIL_OWNER(adm.sb.load_config())
        self.assertEqual(len(sent), 1)
        self.assertIn("bob asked", sent[0])
        self.assertNotIn("ada asked", sent[0])
        self.assertEqual(adm.req_db()["requests"][old]["state"], "waiting")

    def test_wrong_name_closes_without_mail(self):
        rid = self.put("new", "nosuchpackage")
        self.run_worker()
        r = adm.req_db()["requests"][rid]
        self.assertEqual((r["state"], r["by"]), ("declined", "auto"))
        self.assertIn("check the exact name", r["reason"])
        self.assertEqual(self.mails, [])

    def test_approved_but_uninstallable_closes_and_mails_once(self):
        self.install_result = (False, "collision between two packages")
        rid = self.put("approved")
        self.run_worker()
        r = adm.req_db()["requests"][rid]
        self.assertEqual(r["state"], "declined")
        self.assertNotIn(r["state"], adm.REQ_OPEN)
        self.assertEqual(len(self.mails), 1)

    def test_unapproved_uninstallable_asks_owner(self):
        self.install_result = (False, "collision between two packages")
        rid = self.put("new")
        self.run_worker()
        self.assertEqual(adm.req_db()["requests"][rid]["state"], "waiting")
        self.assertEqual(len(self.owner_mail), 1)
        self.assertEqual(adm.request_act({}, rid, "approve")["state"], "approved")

    def test_never_list_declines(self):
        rid = self.put("new", "sudo")
        self.run_worker()
        self.assertEqual((adm.req_db()["requests"][rid]["state"], self.installs), ("declined", []))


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
        self.assertTrue(any(f.get("agent") for f in adm.req_db()["fyi"]))  # the owner account's hourly FYI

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
        self.answer("do", packages=["sudo"])
        self.assertEqual(self.text("install sudo please")["state"], "waiting")
        self.assertEqual(self.installs, [])

    def test_agent_can_install_a_package(self):
        self.answer("do", packages=["postgresql"])
        self.assertEqual(self.text("I need a database")["state"], "done")
        self.assertEqual(self.installs, [(["postgresql"], "ada")])

    def test_with_the_problem_agent_on_only_a_real_question_reaches_the_owner(self):
        asked, on = [], {"PROBLEM_AGENT": "on"}
        self.addCleanup(setattr, adm, "ask_the_owner", adm.ask_the_owner)
        adm.ask_the_owner = lambda cfg, r, text: asked.append(text) or True
        self.addCleanup(setattr, adm, "req_near", adm.req_near)
        adm.req_near = lambda names: "- p7zip: 7-Zip"
        worker = self.run_worker
        self.run_worker = lambda **k: worker(**dict(k, **on))
        turns = []

        def review(*answers):
            left = list(answers)
            self.ag.review = lambda cfg, rec: turns.append(rec) or (dict({"reason": "because", "summary": "s", "commands": [],
                                                                         "packages": [], "owner_about": ""}, **left.pop(0)), "")
        review({"decision": "ask_owner"}, {"decision": "decline"})          # unsure isn't a reason to ask
        self.assertEqual((self.text()["state"], len(turns), asked), ("declined", 2, []))
        review({"decision": "do", "packages": ["sudo"]}, {"decision": "do", "packages": ["postgresql"]})   # another way
        self.assertEqual((self.text()["state"], self.installs, asked), ("done", [(["postgresql"], "ada")], []))
        review({"decision": "ask_owner", "owner_about": "money", "summary": "ada wants a paid tool, 5 dollars a month"})
        r = self.text()
        self.assertEqual((r["state"], asked), ("waiting", ["ada wants a paid tool, 5 dollars a month"]))
        worker(**on)                                                         # asked once, not every hour
        self.assertEqual(len(asked), 1)
        adm.req_update(lambda db: db["requests"][r["id"]].update(asked=int(time.time()) - 15 * 86400))
        worker(**on)                                                         # nobody answered: it closes
        self.assertEqual(adm.req_db()["requests"][r["id"]]["state"], "declined")
        review({"decision": "do", "packages": ["postgresql"]})               # a name nixpkgs doesn't have: the agent finds it
        rid = self.put("new", "postgresql-full")
        worker(**on)
        self.assertEqual((adm.req_db()["requests"][rid]["state"], turns[-1]["near"]), ("done", "- p7zip: 7-Zip"))
        self.assertEqual((self.owner_mail, self.mails), ([], []))

    def test_the_question_to_the_owner_closes_with_its_last_request(self):
        import sbmsg
        closed = []
        for obj, name, fake in ((adm.sb, "owner_account", lambda cfg: pwd.getpwuid(os.getuid())),
                                (sbmsg, "deliver_system", lambda *a, **k: {"id": "a2be55d00ba22c"}),
                                (sbmsg, "mark_done", lambda user, ids, **k: closed.append(ids))):
            p = mock.patch.object(obj, name, fake)
            p.start()
            self.addCleanup(p.stop)
        rids = [self.put("new", "postgresql")]
        adm.req_update(lambda db: db["requests"].__setitem__("ada-2", dict(db["requests"][rids[0]], id="ada-2")))
        with mock.patch("sbfed.role", lambda cfg: "primary"):
            for rid in (*rids, "ada-2"):
                adm.req_stuck({}, rid, "costs money", "money", "ada wants a paid tool")
        adm.request_act({}, rids[0], "decline")
        self.assertEqual(closed, [], "the other one still waits for an answer")
        adm.request_act({}, "ada-2", "done")
        self.assertEqual(closed, [["a2be55d00ba22c"]])

    def test_what_waited_under_the_old_rules_is_decided_and_doubles_close(self):
        on = {"PROBLEM_AGENT": "on"}
        for n in (1, 2):
            adm.req_update(lambda db, n=n: db["requests"].__setitem__(f"ada-{n}", dict(
                id=f"ada-{n}", user="ada", kind="install", packages=["postgresql"], ts=int(time.time()) - 9 * 86400 + n,
                state="waiting", reason="the request agent asks you: x")))
        self.run_worker(**on)
        self.assertEqual([adm.req_db()["requests"][f"ada-{n}"]["state"] for n in (1, 2)], ["done", "installed"])
        self.assertEqual(len(self.installs), 1)

    def test_what_didnt_work_is_tried_again_then_told_to_the_asker_never_to_the_owner(self):
        on, self.install_result = {"PROBLEM_AGENT": "on"}, (False, "no network")
        rid = self.put("new", "postgresql")
        for n in range(len(adm.RETRY_S)):
            self.run_worker(**on)
            r = adm.req_db()["requests"][rid]
            self.assertEqual((r["state"], r["tries"], len(self.installs)), ("waiting", n + 1, n + 1))
            self.run_worker(**on)                                            # not before its time
            self.assertEqual(len(self.installs), n + 1)
            adm.req_update(lambda db: db["requests"][rid].update(retry=1))
        self.run_worker(**on)
        self.assertEqual(adm.req_db()["requests"][rid]["state"], "declined")
        self.assertEqual(self.owner_mail, [])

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


class Install(unittest.TestCase):
    def test_runs_as_the_asker_never_as_root(self):
        calls = []
        with mock.patch.object(adm, "run", lambda cmd, **k: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0)):
            self.assertTrue(adm.req_install(["jq"], "ada")[0])
            self.assertFalse(adm.req_install(["jq"], "root")[0])
        self.assertEqual([(c[:3], c[-1]) for c in calls], [(["runuser", "-u", "ada"], "nixpkgs#jq"),
                                                           (["runuser", "-u", "ada"], "jq")])

    def test_a_refusal_says_why(self):
        """The reason was the last line of Nix's page of advice: a bare "}"."""
        page = """evaluation warning: 'ide' has been renamed
error:
       … while calling the 'warn' builtin

       error: Refusing to evaluate package 'ide-2025.3' in /nix/store/x-source/pkgs/ide.nix:46 because it %s

       Known issues:
        - It has security vulnerabilities.
       Consider using `other-ide`.

       You can install it anyway by allowing this package:
            {
              nixpkgs.config.permittedInsecurePackages = [ "ide-2025.3" ];
            }
"""
        self.assertEqual(adm.nix_error(page % "is marked as insecure"), "ide-2025.3 has known security problems, so Nix refuses it: "
                         "It has security vulnerabilities. Consider using `other-ide`.")
        self.assertIn("isn't free software", adm.nix_error(page % "has an unfree license (‘unfree’)"))
        self.assertEqual(adm.nix_error("\x1b[31;1merror:\x1b[0m unable to download 'https://x': timeout\n(use --show-trace)\n"),
                         "unable to download 'https://x': timeout")
        self.assertEqual(adm.nix_error("odd\n"), "odd")
        self.assertEqual(adm.nix_error(""), "Nix gave no reason")
        with mock.patch.object(adm, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 1, "", page % "is marked as insecure")):
            self.assertIn("security problems", adm.req_install(["ide"], "ada")[1])

    def test_missing_profile_command(self):
        with tempfile.TemporaryDirectory() as home:
            from pathlib import Path
            tool = Path(home) / "store/bin/tool"
            tool.parent.mkdir(parents=True)
            tool.touch(mode=0o755)
            profile = Path(home) / ".nix-profile/bin"
            profile.mkdir(parents=True)
            doc = {"elements": {"different-name": {"attrPath": "legacyPackages.x86_64-linux.tool",
                                                    "storePaths": [str(tool.parent.parent)]}}}
            with mock.patch.object(subprocess, "check_output", return_value=json.dumps(doc)), \
                    mock.patch.object(Path, "home", return_value=Path(home)), mock.patch.object(sys, "argv", ["", "tool"]):
                with self.assertRaises(SystemExit):
                    exec(adm.PROFILE_CHECK, {})
                (profile / "tool").symlink_to(tool)
                exec(adm.PROFILE_CHECK, {})


class PackageNames(unittest.TestCase):
    """nixpkgs names are case sensitive: R and r are different attributes, SDL2 has no lowercase twin."""
    def ingest(self, names):
        spool = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, spool)
        with open(os.path.join(spool, "ada-1.json"), "w") as f:
            json.dump({"install": names}, f)
        got = {"requests": {}}
        with mock.patch.object(adm.sb, "REQUESTS", spool), mock.patch.object(adm.sb, "log_event"), \
                mock.patch.object(adm, "req_update", lambda fn: fn(got)):
            REQ_INGEST({})
        return got["requests"]["ada-1"]

    def test_capitals_are_kept(self):
        self.assertEqual(self.ingest(["R", "SDL2", "python3Packages.requests"])["packages"],
                         ["R", "SDL2", "python3Packages.requests"])

    def test_not_a_name_becomes_a_question(self):
        self.assertEqual(self.ingest(["--impure"])["kind"], "text")

    def test_never_list_ignores_case(self):
        self.assertEqual(adm.never_installed({"REQUEST_NEVER": "sudo linux networkmanager*"},
                                             ["networkmanagerapplet", "NetworkManager", "R"]),
                         ["networkmanagerapplet", "NetworkManager"])


class Hackathon(unittest.TestCase):
    def cfg(self, until, **kw):
        c = dict(adm.sb.DEFAULTS, ADMIN_USERS="ada", HACKATHON_UNTIL=until, **kw)
        return adm.sb.apply_hackathon(c)

    def test_on_overlays_and_opens_requests(self):
        c = self.cfg("2999-01-01 00:00", HACKATHON_USERS="kai")
        self.assertEqual(c["HACKATHON"], "1")
        self.assertEqual(c["REQUEST_OPEN_USERS"].split(), ["ada", "kai"])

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
