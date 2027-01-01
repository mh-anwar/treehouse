"""Machines, per-machine AI accounts, server descriptions and keep running, real memory use, the real disk, agent
rules that follow sudo, and the wired-port netplan file. Stdlib only, no root, no network.
    python3 -m unittest tests.test_machines_servers -v"""

import argparse
import base64
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbcommon as sb  # noqa: E402
import sbrunning  # noqa: E402
import sbshared  # noqa: E402
import sbwebhtml  # noqa: E402
import sbwebservers  # noqa: E402
import sbwebstats  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
TMP = tempfile.mkdtemp(prefix="sbmach-")
_home, os.environ["HOME"] = os.environ.get("HOME"), TMP


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    argv, sys.argv = sys.argv, [os.path.basename(path)]
    try:
        loader.exec_module(mod)
    finally:
        sys.argv = argv
    return mod


box = sbtestenv.load_box()
web = load("sbweb_machines", os.path.join(LIB, "sharedbox-web"))
admin = sbtestenv.load_admin()
if _home is not None:
    os.environ["HOME"] = _home


def read(path):
    with open(path) as f:
        return f.read()


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


class Memory(unittest.TestCase):
    """What a slice really uses: anon + shmem + kernel memory that isn't a cache. Page cache and reclaimable slab
    (left behind by programs that exited) are reported apart, as reclaimable cache."""

    def cg(self, stat, current):
        d = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(d, "memory.stat"), "w") as f:
            f.write("".join(f"{k} {v}\n" for k, v in stat.items()))
        with open(os.path.join(d, "memory.current"), "w") as f:
            f.write(f"{current}\n")
        return d

    def test_system_slice_with_old_cache(self):
        M = 1 << 20
        # a 16G box's system.slice: anon 190M, kernel 390M (mostly dentry cache), file cache 4.6G
        d = self.cg({"anon": 190 * M, "file": 4700 * M, "kernel": 390 * M, "shmem": 4 * M,
                     "slab_reclaimable": 330 * M}, 5300 * M)
        used, cache = sbrunning.mem_split(d)
        self.assertEqual(used, (190 + 4 + 60) * M)
        self.assertEqual(cache, (4700 - 4 + 330) * M)
        self.assertEqual(sbrunning.mem_used(d), used)
        c = sb.read_cgroup(d)
        self.assertEqual((c["mem_used"], c["mem_cache"]), (used, cache))
        self.assertEqual(c["mem"], 5300 * M)  # memory.current stays available, but nothing shows it to people

    def test_old_kernel_and_unreadable(self):
        d = self.cg({"anon": 100, "file": 50, "kernel_stack": 10, "pagetables": 5, "slab_unreclaimable": 7,
                     "slab_reclaimable": 3}, 999)
        self.assertEqual(sbrunning.mem_split(d), (122, 53))
        empty = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(empty, "memory.current"), "w") as f:
            f.write("4096\n")
        self.assertIsNone(sbrunning.mem_split(empty))
        self.assertEqual(sbrunning.mem_used(empty), 4096)  # no memory.stat: memory.current is all there is


class Disk(unittest.TestCase):
    """The admin Disk card used to say "1.4M / 3.0G": the web service can't see /home. It now uses the root-run
    health sampler's numbers (or "/")."""

    def test_from_metrics(self):
        old = sbwebstats.metrics_tail
        self.addCleanup(setattr, sbwebstats, "metrics_tail", old)
        sbwebstats.metrics_tail = lambda s: [{"ts": 1, "disk_free": 40.0, "disk_free_b": 200 << 30, "disk_total_b": 500 << 30}]
        self.assertEqual(sbwebstats.real_disk(), (500 << 30, 200 << 30))
        sbwebstats.metrics_tail = lambda s: [{"ts": 1, "disk_free": 40.0, "disk_free_b": 200 << 30}]  # older sampler lines
        self.assertEqual(sbwebstats.real_disk(), (500 << 30, 200 << 30))
        sbwebstats.metrics_tail = lambda s: []
        v = os.statvfs("/")
        self.assertEqual(sbwebstats.real_disk()[0], v.f_blocks * v.f_frsize)  # "/", never a tiny private mount


class ServeMeta(unittest.TestCase):
    """`box serve`: what a server is for lives in its unit file (X-Treehouse-* lines systemd ignores)."""

    def test_unit_round_trip(self):
        meta = {"about": "Telegram bot for the study group, 100% up", "project": "bot", "by": "alice",
                "agent": "Claude Code", "thread": "thread:abc", "created": "2026-11-28 10:00",
                "importance": "important", "url": "", "keep": True, "hackathon": "pause"}
        text = box.serve_unit_text("bot", "/home/alice/bot", 42003, ["/usr/bin/python3", "bot.py"], meta)
        self.assertIn("Restart=always", text)
        self.assertIn("ManagedOOMPreference=omit", text)
        self.assertIn("X-Treehouse-About=Telegram bot for the study group, 100%% up", text)  # systemd's % doubled
        m = sbrunning.parse_unit_meta(text)
        self.assertEqual(m["about"], "Telegram bot for the study group, 100% up")
        self.assertTrue(m["keep"])
        self.assertEqual(m["hackathon"], "")  # keep running wins: hackathon mode never pauses it
        self.assertEqual((m["port"], m["project"], m["agent"]), ("42003", "bot", "Claude Code"))
        plain = sbrunning.parse_unit_meta(box.serve_unit_text("x", "/w", None, ["/bin/true"],
                                                              {"about": "", "hackathon": "pause"}))
        self.assertFalse(plain["keep"])
        self.assertEqual(plain["hackathon"], "pause")
        self.assertIn("/bin/true", plain["exec"])

    def test_a_port_argument_is_filled_in_by_systemd(self):
        cmd = ["/usr/bin/python3", "-m", "http.server", "--bind", "0.0.0.0", "$PORT"]
        line = next(ln for ln in box.serve_unit_text("web", "/w", 42005, cmd, {}).splitlines()
                    if ln.startswith("ExecStart="))
        self.assertEqual(line, "ExecStart=/usr/bin/python3 -m http.server --bind 0.0.0.0 ${PORT}")
        line = next(ln for ln in box.serve_unit_text("web", "/w", 42005, ["/bin/echo", "a$b", "${PORT}"], {})
                    .splitlines() if ln.startswith("ExecStart="))
        self.assertEqual(line, "ExecStart=/bin/echo 'a$$b' ${PORT}")   # any other $ stays literal
        line = next(ln for ln in box.serve_unit_text("web", "/w", None, ["/bin/echo", "$PORT"], {})
                    .splitlines() if ln.startswith("ExecStart="))
        self.assertEqual(line, "ExecStart=/bin/echo '$$PORT'")         # no port given: nothing to fill in

    def test_options_anywhere(self):
        o, cmd = box.serve_opts(["--about", "my site", "--port", "5", "--important", "--", "python3", "-m", "x"],
                                need_cmd=True)
        self.assertEqual((o.about, o.port, o.important, cmd), ("my site", 5, True, ["python3", "-m", "x"]))
        o, cmd = box.serve_opts(["--about", "a", "--safe-to-stop", "node", "server.js", "--port", "9"], need_cmd=True)
        self.assertEqual(cmd, ["node", "server.js", "--port", "9"])  # after the command: the command's own flags
        with self.assertRaises(SystemExit):
            box.serve_opts(["--nope"])

    def test_add_needs_a_description(self):
        a = argparse.Namespace(action="add", name="web", port=None, follow=False, cmd=["--", "python3", "-V"])
        with self.assertRaises(SystemExit) as cm:
            box.cmd_serve(a)
        self.assertIn("--about", str(cm.exception))
        self.assertIn("--important", str(cm.exception))
        a.cmd = ["--about", "Site", "--", "python3", "-V"]
        with self.assertRaises(SystemExit) as cm:
            box.cmd_serve(a)
        self.assertNotIn("--about \"one plain", str(cm.exception))
        self.assertIn("--safe-to-stop", str(cm.exception))

    def test_adding_a_running_server_again_follows_the_new_command(self):
        """`enable --now` leaves a running server as it is, so it said "started" and the old command went on."""
        units, did, state, fail, taken, ranged = tempfile.mkdtemp(dir=TMP), [], ["inactive"], [], [False], [None]

        def sctl(*args, capture=False):
            if args[0] == "is-active":
                return subprocess.CompletedProcess(args, 0, state[0] + "\n", "")
            if args[0] in ("enable", "restart"):
                did.append(" ".join(x for x in args if not x.endswith(".service")))
                if fail:
                    return subprocess.CompletedProcess(args, 1, "", "no")
                state[0] = "active"
            return subprocess.CompletedProcess(args, 0, "", "")

        def add(*cmd, about="Site", port="42005", ok=True):
            did.clear()
            out = io.StringIO()
            a = argparse.Namespace(action="add", name="web", port=None, follow=False,
                                   cmd=["--about", about, "--important", *(["--port", port] if port else []), "--", *cmd])
            with mock.patch.object(box, "UNIT_DIR", units), mock.patch.object(box, "sctl", sctl), \
                    mock.patch.object(box, "serve_workdir", lambda cwd, c: (TMP, "")), mock.patch.object(box, "ports", lambda: ranged[0]), \
                    mock.patch.object(box, "port_in_use", lambda p: taken[0] and p == 42005), \
                    mock.patch.object(box.shutil, "which", lambda c, **k: "/bin/" + c), contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                box.cmd_serve(a)
            self.assertEqual(not cm.exception.code, ok, cm.exception.code)
            return out.getvalue()
        def forget():
            shutil.rmtree(os.path.dirname(box.applied_path("x")), ignore_errors=True)
        forget()
        self.addCleanup(forget)
        self.assertIn("started web on port 42005", add("sh", "-c", "one $PORT"))
        self.assertEqual(did, ["enable --now"])
        said = add("node", "two.js", port=None)       # keeps its port without being told, whatever the command says
        self.assertIn("restarted web with its new settings on port 42005", said)
        self.assertEqual(did, ["enable", "restart"])
        said = add("node", "two.js", about="Another sentence")
        self.assertIn("wasn't restarted", said)
        self.assertEqual(did, ["enable --now"])
        self.assertIn("Another sentence", read(os.path.join(units, "sb-web.service")))
        fail.append(1)                                # saved, but the old command went on: a retry has to restart it
        add("node", "three.js", ok=False)
        fail.clear()
        self.assertIn("restarted", add("node", "three.js"))
        forget()                                      # started before treehouse kept a note
        self.assertIn("restarted", add("node", "three.js"))
        state[0] = "failed"
        self.assertIn("started web on port 42005", add("node", "four.js", port=None))
        state[0], taken[0] = "failed", True           # its port went to something else meanwhile
        with self.assertRaises(AssertionError):
            add("node", "four.js", port=None)
        ranged[0] = (42000, 42010)
        self.assertIn("on port 42001", add("node", "four.js", port=None))
        before, state[0], ranged[0] = read(os.path.join(units, "sb-web.service")), "failed", (42004, 42006)
        with mock.patch.object(box, "portal_unit_port", lambda n: "42005"), self.assertRaisesRegex(AssertionError, "Every port"):
            add("node", "five.js", port=None)
        self.assertEqual(read(os.path.join(units, "sb-web.service")), before)

    def test_two_changes_to_one_server_wait_for_each_other(self):
        order, inside = [], threading.Event()

        def slow(a):
            order.append("in " + a.cmd)
            inside.set()
            time.sleep(0.2)
            order.append("out " + a.cmd)
        with mock.patch.object(box, "_cmd_serve", slow):
            ts = [threading.Thread(target=box.cmd_serve, args=(argparse.Namespace(name="web", action="add", cmd=c),)) for c in "ab"]
            ts[0].start()
            inside.wait(10)
            ts[1].start()
            for t in ts:
                t.join(20)
        self.assertEqual(order, ["in a", "out a", "in b", "out b"])

    def test_a_server_that_changes_itself_while_it_stops_gets_an_answer(self):
        """The restart waits for the server, and the server's own `box serve describe` waited for the restart."""
        units = tempfile.mkdtemp(dir=TMP)
        with open(os.path.join(units, "sb-web.service"), "w") as f:
            f.write(box.serve_unit_text("web", TMP, None, ["/bin/true"], {"about": "Site"}))
        said = []

        def other():
            a = argparse.Namespace(action="describe", name="web", cmd=["--about", "Me"])
            for call in (lambda: box.cmd_serve(a), lambda: box.portal_serve_set("web", "keep", "on")):
                try:
                    said.append(call())
                except SystemExit as ex:
                    said.append(str(ex))
        with mock.patch.object(box, "SERVER_WAIT", 0.1), mock.patch.object(box, "UNIT_DIR", units), box.server_lock("sb-web.service"):
            t = threading.Thread(target=other)
            t.start()
            t.join(30)
        self.assertIn("still under way", said[0])
        self.assertIn("still under way", said[1]["error"])

    def test_a_stop_from_the_page_sees_keep_running_that_was_just_set(self):
        did, keep = [], [False]
        item = {"key": "u:sb-web.service", "name": "web", "stop": "server", "unit": "sb-web.service", "keep": False}

        def stop(force=False):
            return box.portal_running_stop(item["key"], force)
        with mock.patch.object(box.sbrunning, "running", lambda *a: []), mock.patch.object(box.sbrunning, "with_meta", lambda *a: []), \
                mock.patch.object(box.sbrunning, "find", lambda *a: item), mock.patch.object(box, "serve_meta", lambda n: {"keep": keep[0]}), \
                mock.patch.object(box, "_serve_op", lambda op, u: did.append(op) or subprocess.CompletedProcess([], 0, "", "")):
            said = []
            t = threading.Thread(target=lambda: said.append(stop()))
            with box.server_lock("sb-web.service"):
                t.start()
                t.join(0.3)
                keep[0] = True          # `box serve add --keep-running` ends, and the stop gets its turn
            t.join(30)
            self.assertIn("marked keep running", said[0]["error"])
            self.assertEqual(did, [])
            self.assertTrue(stop(force=True)["ok"])
            keep[0] = False
            self.assertTrue(stop()["ok"])
        self.assertEqual(did, ["stop", "stop"])

    def test_the_dashboard_reads_and_writes_a_server_in_one_step(self):
        """A pause for hackathons, chosen on the page, undid a keep running that came between."""
        units, inside, go = tempfile.mkdtemp(dir=TMP), threading.Event(), threading.Event()
        path = os.path.join(units, "sb-web.service")
        with open(path, "w") as f:
            f.write(box.serve_unit_text("web", TMP, None, ["/bin/true"], {"about": "Site"}))
        real = box.serve_meta

        def slow(name):
            m = real(name)
            if threading.current_thread() is page:
                inside.set()
                go.wait(5)
            return m
        with mock.patch.object(box, "UNIT_DIR", units), mock.patch.object(box, "sctl", lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")), \
                mock.patch.object(box, "serve_meta", slow), \
                mock.patch.object(box.sbrunning, "server_meta", lambda home, n: sbrunning.parse_unit_meta(read(path))), \
                contextlib.redirect_stdout(io.StringIO()):
            page = threading.Thread(target=box.portal_serve_set, args=("web", "hackathon", "pause"))
            page.start()
            inside.wait(10)
            cli = threading.Thread(target=box.cmd_serve, args=(argparse.Namespace(name="web", action="keep", cmd=["on"]),))
            cli.start()
            cli.join(0.3)
            go.set()
            for t in (page, cli):
                t.join(30)
        meta = sbrunning.parse_unit_meta(read(path))
        self.assertTrue(meta.get("keep"), meta)
        self.assertNotEqual(meta.get("hackathon"), "pause")

    def test_running_items_get_their_description(self):
        d = os.path.join(TMP, "h1", ".config", "systemd", "user")
        os.makedirs(d)
        with open(os.path.join(d, "sb-blog.service"), "w") as f:
            f.write(box.serve_unit_text("blog", "/w", 1, ["/bin/true"], {"about": "The blog", "keep": True}))
        items = sbrunning.with_meta([{"unit": "sb-blog.service", "kind": "server"}, {"unit": "sb-t3.service"}],
                                    os.path.join(TMP, "h1"))
        self.assertEqual((items[0]["about"], items[0]["keep"]), ("The blog", True))
        self.assertNotIn("about", items[1])

    def test_hackathon_pause_needs_root(self):
        self.assertEqual(sb.hackathon_servers(sb.load_config(), True), "" if os.geteuid() else sb.hackathon_servers(
            sb.load_config(), True))


class ServersAfterStartup(unittest.TestCase):
    """A server that used up its restarts before the network was there is started again once the machine is online."""

    def tick(self, online=True, **changed):
        jan = load("sbjan_boot", os.path.join(LIB, "sharedbox-janitor"))
        unit = dict({"Id": "sb-bot.service", "ActiveState": "failed", "Result": "start-limit-hit", "UnitFileState": "enabled",
                     "InactiveEnterTimestampMonotonic": "58000000"}, **changed)
        other = {"Id": "sb-site.service", "ActiveState": "active", "Result": "success", "UnitFileState": "enabled",
                 "InactiveEnterTimestampMonotonic": "0"}
        show = "\n\n".join("\n".join(f"{k}={v}" for k, v in u.items()) for u in (other, unit)) + "\n"
        ran = []

        def run(cmd, **kw):
            mine = cmd[:4] == ["systemctl", "--user", "-M", "ada@"]
            ran.append(cmd[4:] if mine else cmd)
            return subprocess.CompletedProcess(cmd, 0, show if mine and cmd[4] == "show" else "", "")

        ada = mock.Mock(pw_uid=1001, pw_name="ada")
        status = {"BackendState": "Running" if online else "Starting", "Self": {"Online": online}}
        with mock.patch.object(jan.sb, "tailscale_status", lambda: status), mock.patch.object(jan.subprocess, "run", run), \
                mock.patch.object(jan.os.path, "isdir", lambda p: True), contextlib.redirect_stdout(io.StringIO()):
            jan.retry_boot_servers([ada])
        return [c for c in ran if "show" not in c]

    def test_started_again_once_online(self):
        self.assertEqual(self.tick(), [["reset-failed", "sb-bot.service"], ["start", "--no-block", "sb-bot.service"]])

    def test_left_alone(self):
        for why, kw in {"still offline": {"online": False},
                        "gave up long after startup": {"InactiveEnterTimestampMonotonic": "900000000"},
                        "turned off by a person": {"UnitFileState": "disabled"},
                        "still restarting": {"ActiveState": "activating"},
                        "T3 has its own care": {"Id": "sb-t3.service"}}.items():
            with self.subTest(why):
                self.assertEqual(self.tick(**kw), [])


class GroupServers(unittest.TestCase):
    def test_always_kept_running(self):
        cfg = sb.load_config()
        u = sbshared.render_unit(cfg, "web", ["/usr/bin/python3", "app.py"], 42060)
        self.assertIn("Restart=always", u)
        self.assertIn("ManagedOOMPreference=omit", u)
        self.assertNotIn("OOMScoreAdjust=500", u)
        self.assertIn("ManagedOOMPreference=omit", sbshared.KEEP_DROPIN)


class Accounts(unittest.TestCase):
    """Which account each AI login is, from the agents' own files (never a token)."""

    def jwt(self, claims):
        b = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
        return f"x.{b}.y"

    def test_login_account(self):
        home = box.HOME
        os.makedirs(os.path.join(home, ".codex"), exist_ok=True)
        with open(os.path.join(home, ".codex", "auth.json"), "w") as f:
            json.dump({"tokens": {"id_token": self.jwt({"email": "me@chatgpt.example"})}}, f)
        self.assertEqual(box.login_account("codex"), "me@chatgpt.example")
        os.makedirs(os.path.dirname(box.AGY_TOKEN), exist_ok=True)
        with open(box.AGY_TOKEN, "w") as f:
            json.dump({"token": "secret", "id_token_email": "me@gmail.example"}, f)
        self.assertEqual(box.login_account("antigravity"), "me@gmail.example")
        with open(os.path.join(home, ".codex", "auth.json"), "w") as f:
            json.dump({"tokens": {"id_token": self.jwt({"email": "<script>@x"})}}, f)
        self.assertEqual(box.login_account("codex"), "")  # anything that isn't a plain email is dropped
        self.assertEqual(box.login_account("claude"), "")  # no OAuth credentials: the one-year token has no email

    def test_new_actions_are_allowed_for_the_owner(self):
        for act in ("peer-code", "logout", "peer-logout", "serve-set", "running-stop-any"):
            self.assertIn(act, admin.OWNER_PORTAL_ACTIONS)
            self.assertIn(act, web.OWNER_ACTIONS)
        self.assertEqual(admin.ACCOUNT_KEYS, ("claude", "codex", "antigravity"))


class StopAnything(unittest.TestCase):
    def test_owner_stop_refuses_unknown(self):
        cfg = sb.load_config()
        self.assertFalse(admin.running_stop_any(cfg, "owner", {"user": "nobody-here", "key": "u:sb-x.service"})["ok"])
        self.assertFalse(admin.running_stop_any(cfg, "owner", {"user": "alice", "key": "-rf"})["ok"])
        self.assertIn("running-stop-any", admin.OWNER_PORTAL_ACTIONS)

    def test_confirmations_say_whose_it_is(self):
        btn = sbwebhtml.portal_btn("tok", "/_box")
        items = [{"key": "u:sb-t3.service", "kind": "t3", "name": "T3", "stop": "t3", "mem": 1},
                 {"key": "u:sb-bot.service", "kind": "server", "name": "bot", "stop": "server", "mem": 1, "keep": True,
                  "about": "Study group bot"}]
        theirs = "".join(sbwebservers.run_rows(items, btn, "jo42", "owner"))
        self.assertIn("This is jo42&#x27;s T3. Their open chats disconnect", theirs.replace("\\u2019", "'"))
        self.assertIn("jo42 marked it keep running", theirs)
        self.assertNotIn("confirm(", theirs)  # said in the page, never a browser pop-up
        self.assertIn("name='force' value='1'", theirs)
        self.assertIn("running-stop-any", theirs)
        self.assertIn("Study group bot", theirs)
        own = "".join(sbwebservers.run_rows(items, btn))  # a person's own Running card: no Stop for T3 Code
        self.assertEqual(own.count("running-stop\""), 1)
        self.assertNotIn("This is", own)


class Rules(unittest.TestCase):
    def test_sudo_section_follows_the_account(self):
        tpl = read(os.path.join(ROOT, "share", "AGENTS.md"))
        self.assertIn("{sudo_section}", tpl)
        self.assertNotIn("No sudo, ever", tpl)
        self.assertIn("No sudo, ever", box.NO_SUDO)
        has = box.HAS_SUDO.format(user="rowan", host="oakbox")
        self.assertIn("`rowan` can use `sudo` without a password on oakbox", has)
        self.assertNotIn("Never run `sudo`", has)
        old = box.sudo_mode
        self.addCleanup(setattr, box, "sudo_mode", old)
        box.sudo_mode = lambda: "yes"
        self.assertIn("can use `sudo`", box.rule_fields()["sudo_section"])
        box.sudo_mode = lambda: "no"
        self.assertIn("No sudo, ever", box.rule_fields()["sudo_section"])

    def test_docker_follows_the_account(self):
        with mock.patch.object(box, "docker_shared", lambda: True):
            f = box.rule_fields()
            self.assertIn("ready", f["docker_rule"])
            self.assertIn("no setup", f["docker_missing"])
        with mock.patch.object(box, "docker_shared", lambda: False), \
                mock.patch.object(box, "docker_rootless", lambda: False):
            self.assertIn("isn't installed", box.rule_fields()["docker_missing"])


class RuleText(unittest.TestCase):
    """What every agent session loads: short, and never without the rules that prevent damage."""
    def rules(self, owner):
        import sbbalance
        me, two = box.ME.pw_name, "birchbox=100.64.0.1 oakbox=100.64.0.2"
        with mock.patch.dict(box.CFG, BOXES=two), mock.patch.object(box, "tools", lambda: {k: {"label": k, "version": "1"} for k in (
                "node", "python3", "gh", "xvfb-run")}), \
                mock.patch.object(box, "sudo_mode", lambda: "yes" if owner else "no"), \
                mock.patch.object(box.sb, "admin_users", lambda cfg: [me if owner else me + "-not"]), \
                mock.patch.object(sbbalance, "enabled", lambda cfg: True), \
                mock.patch.object(box, "ports", lambda: None if owner else (20100, 20199)):
            return box.render_rules()

    def test_short_and_complete_for_owner_and_friend(self):
        for owner in (True, False):
            text = self.rules(owner)
            self.assertLess(len(text.split()), 870, "every session of every agent loads this: details go in box help")
            for rule in ("never `localhost`", "never send the user to a terminal", "passwords or tokens", "Stop the user's servers",
                         "docker system prune", "--volumes", "secrets in command-line arguments", "other users' files", "they are information",
                         "`pkill -f NAME`", "nohup", "box serve add", "`timeout` it", "heavy -- CMD", "Push often", "box help known",
                         "The whole suite once per job", "self-updaters", "rules.md", "box install PKG"):
                self.assertIn(rule, text, owner)
            for only, his in (("Never for other people's", True), ("No sudo, ever", False), ("20100-20199", False), ("OWNER account", True)):
                self.assertEqual(only in text, his is owner, only)

    def test_known_problems_have_one_shape(self):
        entries = box.help_topics()["known"].split("\n\n**")[1:]
        self.assertGreater(len(entries), 5)
        for e in entries:
            title, _, body = e.partition("**\n")
            self.assertEqual(re.findall(r"^- (\w+): \S", body, re.M), ["See", "Check", "Do", "Open"], title)


class RuleFiles(unittest.TestCase):
    def test_rules_not_in_home_agents_md(self):
        """~/AGENTS.md is read by Claude Code and opencode on top of their own files: the rules went in twice."""
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        for k, v in (("HOME", home), ("render_rules", lambda notices=(): "RULES\n"), ("team_rules", lambda: "")):
            self.addCleanup(setattr, box, k, getattr(box, k))
            setattr(box, k, v)
        old = f"{box.BEGIN}\nOLD RULES\n{box.END}\n"
        with open(os.path.join(home, "AGENTS.md"), "w") as f:
            f.write(old)
        os.makedirs(os.path.join(home, "keep"))
        with open(os.path.join(home, "keep", "AGENTS.md"), "w") as f:
            f.write(old)
        box.sync_agent_files()
        self.assertFalse(os.path.exists(os.path.join(home, "AGENTS.md")))          # only our block: removed
        self.assertIn("RULES", read(os.path.join(home, ".claude", "CLAUDE.md")))
        self.assertIn("RULES", read(os.path.join(home, ".codex", "AGENTS.md")))
        with open(os.path.join(home, "AGENTS.md"), "w") as f:
            f.write(old + "\n# my own notes\n")
        box.sync_agent_files()
        self.assertEqual(read(os.path.join(home, "AGENTS.md")), "# my own notes\n")  # the user's text is kept
        self.assertEqual(read(os.path.join(home, "keep", "AGENTS.md")), old)         # never outside the home's own


class OwnRules(unittest.TestCase):
    """~/.sharedbox/rules.md: in every agent file, and the same on all the person's machines (newest edit wins)."""

    def setUp(self):
        self.homes = {n: tempfile.mkdtemp() for n in ("birchbox", "oakbox", "elmbox")}
        for h in self.homes.values():
            self.addCleanup(shutil.rmtree, h)
        for k, v in (("HOME", self.homes["birchbox"]), ("render_rules", lambda notices=(): "RULES\n"),
                     ("team_rules", lambda: ""), ("rule_notices", lambda *a: []),
                     ("fed_remote_json", self.remote)):
            self.addCleanup(setattr, box, k, getattr(box, k))
            setattr(box, k, v)

    def remote(self, dest, cmd, input_text=None, timeout=0):
        """Another machine answering over SSH: the same functions, run in its home."""
        import contextlib
        import io
        here, box.HOME = box.HOME, self.homes[dest]
        old_in, sys.stdin = sys.stdin, io.StringIO(input_text or "")
        try:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                {"box _rules-export": box.cmd_rules_export, "box _rules-import": box.cmd_rules_import}[cmd](None)
            return json.loads(out.getvalue())
        finally:
            box.HOME, sys.stdin = here, old_in

    def write(self, name, text, mtime):
        p = os.path.join(self.homes[name], ".sharedbox", "rules.md")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
        os.utime(p, (mtime, mtime))

    def rules(self, name):
        try:
            return read(os.path.join(self.homes[name], ".sharedbox", "rules.md"))
        except OSError:
            return None

    def test_in_every_agent_file_inside_the_block(self):
        self.write("birchbox", "## Quirks\n- dd is not GNU dd\n", 1000)
        box.sync_agent_files()
        for rel in box.AGENT_FILES:
            text = read(os.path.join(box.HOME, rel))
            self.assertIn("- dd is not GNU dd", text, rel)
            self.assertLess(text.index("dd is not"), text.index(box.END), rel)  # managed: never a second copy
        box.sync_agent_files()
        self.assertEqual(read(os.path.join(box.HOME, ".claude", "CLAUDE.md")).count("dd is not"), 1)

    def test_newest_copy_wins_on_every_machine(self):
        peers = {"oakbox": "oakbox", "elmbox": "elmbox"}
        self.write("birchbox", "old\n", 1000)
        self.write("oakbox", "new\n", 2000)                       # edited later on another machine; elmbox has none
        res = box.own_rules_sync(peers)
        self.assertEqual(res, {"oakbox": "received", "elmbox": "sent"})
        self.assertEqual([self.rules(n) for n in ("birchbox", "oakbox", "elmbox")], ["new\n"] * 3)
        self.assertIn("new", read(os.path.join(box.HOME, ".codex", "AGENTS.md")))  # this machine's files refreshed
        self.assertIn("new", read(os.path.join(self.homes["elmbox"], ".gemini", "GEMINI.md")))  # and theirs
        self.write("birchbox", "", 3000)                            # emptied here: the empty file wins too
        box.own_rules_sync(peers)
        self.assertEqual([self.rules(n) for n in ("oakbox", "elmbox")], ["", ""])
        self.assertNotIn("own rules", read(os.path.join(box.HOME, ".claude", "CLAUDE.md")))

    def test_an_older_copy_is_never_taken(self):
        self.write("oakbox", "newer\n", 2000)
        r = self.remote("oakbox", "box _rules-import", json.dumps({"text": "older\n", "mtime": 1000}))
        self.assertEqual((r["changed"], self.rules("oakbox")), (False, "newer\n"))


class GuardHook(unittest.TestCase):
    def test_added_once_and_never_put_back(self):
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(setattr, box, "HOME", box.HOME)
        box.HOME = home
        p = os.path.join(home, ".claude", "settings.json")
        os.makedirs(os.path.dirname(p))
        with open(p, "w") as f:
            json.dump({"theme": "dark", "hooks": {"PreToolUse": [{"matcher": "Edit", "hooks": []}]}}, f)
        box.sync_guard_hook()
        box.sync_guard_hook()
        cfg = json.loads(read(p))
        self.assertEqual(cfg["theme"], "dark")                                    # nothing else touched
        pre = cfg["hooks"]["PreToolUse"]
        self.assertEqual([g["matcher"] for g in pre], ["Edit", "Bash"])           # once
        self.assertEqual(pre[1]["hooks"][0]["command"], box.GUARD_HOOK)
        cfg["hooks"]["PreToolUse"] = pre[:1]                                      # the user takes it out
        with open(p, "w") as f:
            json.dump(cfg, f)
        box.sync_guard_hook()
        self.assertEqual(len(json.loads(read(p))["hooks"]["PreToolUse"]), 1)       # and it stays out
        with open(p, "w") as f:
            f.write("{not json")
        os.unlink(os.path.join(home, ".sharedbox", "guard-hook-added"))
        box.sync_guard_hook()
        self.assertEqual(read(p), "{not json")                                    # a broken file is left alone


class RulesReport(unittest.TestCase):
    def test_counts_what_the_guard_would_refuse(self):
        import time
        import sbme
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home)
        self.addCleanup(setattr, box, "HOME", box.HOME)
        box.HOME = home
        os.makedirs(os.path.dirname(sbme.db_path(home)), exist_ok=True)
        con = sbme.connect(sbme.db_path(home))
        now = time.time()
        con.execute("INSERT INTO sessions(id, agent) VALUES ('oakbox:claude:1', 'claude'), ('oakbox:codex:2', 'codex')")
        con.executemany("INSERT INTO tool_calls(sid, ts, name, input, output) VALUES (?, ?, ?, ?, ?)", [
            ("oakbox:claude:1", now, "Bash", "pkill -f server.py; npm start", "Exit code 144"),
            ("oakbox:codex:2", now, "exec", "nohup ./run.sh &", ""),
            ("oakbox:claude:1", now, "Bash", "ls -la", ""),
            ("oakbox:claude:1", now - 30 * 86400, "Bash", "pkill -f old.py", "Exit code 144"),  # too old
        ])
        con.execute("INSERT INTO messages(sid, ts, role, text) VALUES ('oakbox:claude:1', ?, 'assistant', "
                    "'Open http://localhost:3000')", (now,))
        con.commit()
        con.close()
        r = box.rules_report(7)
        self.assertTrue(r["guard"])
        self.assertEqual(r["shell_commands"], 3)
        self.assertEqual(r["breaks"]["pkill -f (kills its own shell)"], {"claude": 1})
        self.assertEqual(r["breaks"]["nohup/setsid/disown (hidden processes)"], {"codex": 1})
        self.assertEqual((r["shells_killed_themselves"], r["localhost_links"]), (1, 1))


class Help(unittest.TestCase):
    def test_servers_topic_asks_for_descriptions(self):
        t = box.help_topics()
        self.assertIn("--about", t["servers"])
        self.assertIn("--keep-running", t["servers"])
        self.assertIn("box serve hackathon", t["hackathon"] + t["servers"])
        self.assertIn("--on MACHINE", t["logins"])
        self.assertFalse(re.search(r"\bthe box\b", t["servers"] + t["hackathon"] + t["logins"]))



class TuneShell(unittest.TestCase):
    def test_nvm_loaded_inside_an_if_block_leaves_a_shell_that_parses(self):
        """Only the nvm lines of `if [ -s .../nvm.sh ]; then . .../nvm.sh; fi` went, leaving an orphan `fi`."""
        import subprocess
        src = ('case $- in *i*) ;; *) return;; esac\nexport NVM_DIR="$HOME/.nvm"\n'
               'if [ -s "$NVM_DIR/nvm.sh" ]; then\n  . "$NVM_DIR/nvm.sh"\nfi\n'
               'if [ -s "$NVM_DIR/bash_completion" ]; then\n  \\. "$NVM_DIR/bash_completion"\nfi\nalias ll="ls -l"\n')
        new, changed = box.fast_nvm_rewrite(src)
        self.assertTrue(changed)
        self.assertNotIn("\nfi", new.split(box.FAST_NVM_END)[1])
        self.assertIn('alias ll="ls -l"', new)
        with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
            f.write(new)
        self.addCleanup(os.unlink, f.name)
        self.assertEqual(subprocess.run(["bash", "-n", f.name]).returncode, 0)
        self.assertTrue(box.shell_syntax_ok(f.name))
        with open(f.name, "a") as g:
            g.write("fi\n")
        self.assertFalse(box.shell_syntax_ok(f.name))   # tune_shell puts the files back when this fails

    def test_nvm_block_regex_is_linear(self):
        import time
        text = 'if [ -s "$NVM_DIR/nvm.sh" ]; then\n' + "# load nvm.sh (see nvm.sh)\n" * 40   # no `fi`
        t = time.monotonic()
        self.assertEqual(box.NVM_IF_BLOCK_RE.sub("", text), text)
        self.assertLess(time.monotonic() - t, 1)   # 2^lines before: 22 such lines took 8 s

    def test_a_file_that_never_parsed_doesnt_block_the_rewrite(self):
        from unittest import mock
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        with open(os.path.join(home, ".bashrc"), "w") as f:   # zsh syntax: `bash -n` fails before and after
            f.write('setopt prompt_subst\nfor x (a b) echo $x\n. "$HOME/.nvm/nvm.sh"\n')
        with mock.patch.object(box, "shell_probe", lambda h: (10.0, "v24")), \
                mock.patch.object(box, "eager_nvm_files", lambda h: [".bashrc"]):
            ok, msg = box.tune_shell(home)
        self.assertTrue(ok, msg)

    def test_t3_is_never_listed_as_the_users_server(self):
        from unittest import mock
        out = "sb-t3.service loaded active running T3\nsb-t3-proxy.service loaded active running p\n" \
              "sb-bot.service loaded active running bot\n"
        with mock.patch.object(box, "sctl", lambda *a, **k: type("R", (), {"stdout": out})()), \
                mock.patch.object(box.os, "listdir", lambda d: ["sb-t3.service", "sb-t3-proxy.service", "sb-old.service"]):
            self.assertEqual([s["name"] for s in box.list_services()], ["bot", "old"])

if __name__ == "__main__":
    unittest.main()
