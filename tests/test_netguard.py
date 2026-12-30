"""net-guard (sharedbox-netguard): the decision logic (simulated network states -> actions, the reboot rate limit,
no reboot during an update, a new boot resets an outage), parsing (sysfs links, processes of an
update), the telemetry hook, the `box tune` checks, and the shipped units/rules. Stdlib only, no root, no network.
    python3 -m unittest tests.test_netguard -v"""

import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbtelemetry as T  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


ng = load("sbnetguard_test", os.path.join(LIB, "sharedbox-netguard"))
tune = load("sbtune_netguard", os.path.join(LIB, "sharedbox-tune"))

CFG = {"on": True, "t1": 120.0, "t2": 300.0, "t3": 1200.0, "reboot_every": 6 * 3600.0}


def obs(path_ok=True, ts="ok", **kw):
    o = {"path_ok": path_ok, "ts": ts, "wifi": {}, "dongle_state": "",
         "pkg_busy": False, "boot_id": "b1"}
    o.update(kw)
    return o


def names(acts):
    return [a for a, _ in acts]


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


class LinkedCommand(unittest.TestCase):
    def test_helpers_are_next_to_real_program(self):
        with tempfile.TemporaryDirectory() as d:
            link = os.path.join(d, "netguard")
            os.symlink(os.path.join(LIB, "sharedbox-netguard"), link)
            linked = load("linked_netguard", link)
            self.assertIsNotNone(linked.wifiguard())
            with (mock.patch.object(linked, "run", return_value=(75, "")) as run,
                  mock.patch.object(linked, "networkd_active", return_value=False),
                  mock.patch.object(linked, "journal_notice"),
                  mock.patch.object(linked, "systemctl") as ctl):
                linked.act("reboot", {"links": {}})
                self.assertEqual(run.call_args.args[0][0], os.path.join(LIB, "sharedbox-recovery"))
                ctl.assert_not_called()


class Decide(unittest.TestCase):
    def run_outage(self, seconds, o=None, st=None, start=10_000):
        """Ticks every 30 s from `start` for `seconds` with the network down; returns [(t, actions)], state."""
        st = dict(st or {"boot_id": "b1"})
        out = []
        for t in range(0, seconds + 1, 30):
            acts, st = ng.decide(o or obs(path_ok=False, ts="down"), st, start + t, CFG)
            if acts:
                out.append((t, names(acts)))
        return out, st

    def test_healthy_does_nothing(self):
        acts, st = ng.decide(obs(), {"boot_id": "b1"}, 1000, CFG)
        self.assertEqual(acts, [])
        self.assertIsNone(st["down_since"])

    def test_escalation_timeline(self):
        out, st = self.run_outage(1200)
        self.assertEqual(out, [(120, ["reconfigure"]), (300, ["restart"]), (1200, ["reboot"])])
        self.assertEqual(st["last_reboot"]["ts"], 10_000 + 1200)
        self.assertEqual(st["steps"], ["reconfigure", "restart"])

    def test_restart_repeats_every_15_min_while_down(self):
        cfg = dict(CFG, t3=0)   # never reboot: see the repeats
        st, got = {"boot_id": "b1"}, []
        for t in range(0, 2400, 30):
            acts, st = ng.decide(obs(path_ok=False, ts="down"), st, 10_000 + t, cfg)
            got += [(t, a) for a in names(acts)]
        self.assertEqual(got, [(120, "reconfigure"), (300, "restart"), (1200, "restart"), (2100, "restart")])

    def test_short_blip_does_nothing_and_recovers_quietly(self):
        st = {"boot_id": "b1"}
        acts, st = ng.decide(obs(path_ok=False, ts="down"), st, 1000, CFG)
        self.assertEqual(acts, [])
        acts, st = ng.decide(obs(), st, 1060, CFG)
        self.assertEqual(names(acts), ["recovered"])
        self.assertIsNone(st["down_since"])

    def test_recovered_after_actions_records_the_outage(self):
        _, st = self.run_outage(400)
        acts, st = ng.decide(obs(), st, 10_000 + 430, CFG)
        self.assertEqual(names(acts), ["recovered"])
        self.assertEqual(st["last_outage"]["steps"], ["reconfigure", "restart"])
        self.assertEqual(st["steps"], [])

    def test_no_reboot_during_dpkg_and_said_once(self):
        out, st = self.run_outage(1500, obs(path_ok=False, ts="down", pkg_busy=True))
        flat = [a for _, acts in out for a in acts]
        self.assertNotIn("reboot", flat)
        self.assertEqual(flat.count("reboot_blocked"), 1)
        self.assertIn("system update", st["blocked"])
        # dpkg finished: the next tick reboots
        acts, st = ng.decide(obs(path_ok=False, ts="down"), st, 10_000 + 1530, CFG)
        self.assertIn("reboot", names(acts))

    def test_reboot_rate_limit(self):
        st = {"boot_id": "b1", "last_reboot": {"ts": 10_000 - 2 * 3600}}
        out, st = self.run_outage(1500, st=st)
        flat = [a for _, acts in out for a in acts]
        self.assertNotIn("reboot", flat)
        self.assertIn("reboot_blocked", flat)
        self.assertIn("already rebooted", st["blocked"])
        st2 = {"boot_id": "b1", "last_reboot": {"ts": 10_000 - 7 * 3600}}
        out, _ = self.run_outage(1200, st=st2)
        self.assertIn("reboot", out[-1][1])

    def test_no_reboot_when_the_router_answers(self):
        # LAN fine, internet/Tailscale down: rebooting this box can't fix the ISP
        out, st = self.run_outage(1500, obs(path_ok=True, ts="down"))
        flat = [a for _, acts in out for a in acts]
        # only Tailscale is down: the working local network is left alone, only tailscaled restarts
        self.assertNotIn("reconfigure", flat)
        self.assertNotIn("restart", flat)
        self.assertIn("ts_restart", flat)
        self.assertNotIn("reboot", flat)
        self.assertIn("router answers", st["blocked"])

    def test_actions_reach_the_journal(self):
        import io
        from unittest import mock
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"JOURNAL_STREAM": "8:1"}), mock.patch("sys.stdout", buf):
            ng.log({}, "restart", "down 5m")
        self.assertTrue(buf.getvalue().startswith("<4>net-guard: restart"))
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch("sys.stdout", buf):
            ng.journal_notice("net-guard: x")
        self.assertEqual(buf.getvalue(), "net-guard: x\n")

    def test_reboot_off(self):
        out, _ = ng.decide(obs(path_ok=False, ts="down"), {"boot_id": "b1", "down_since": 1}, 99_999,
                           dict(CFG, t3=0))
        self.assertNotIn("reboot", names(out))

    def test_new_boot_starts_a_new_outage(self):
        # down since long before a reboot: the new boot must not reboot again right away
        st = {"boot_id": "old", "down_since": 1000, "steps": ["reconfigure", "restart"], "last_restart": 1300}
        acts, st = ng.decide(obs(path_ok=False, ts="down", boot_id="b2"), st, 5000, CFG)
        self.assertEqual(acts, [])
        self.assertEqual((st["down_since"], st["steps"], st["boot_id"]), (5000, [], "b2"))

    def test_tailscale_logged_out_isnt_an_outage(self):
        acts, st = ng.decide(obs(path_ok=True, ts="n/a"), {"boot_id": "b1"}, 1000, CFG)
        self.assertEqual((acts, st["down_since"]), ([], None))

    def test_stuck_usb_wifi_gets_usb_reset_with_the_restart(self):
        out, _ = self.run_outage(330, obs(path_ok=False, ts="down", stuck_usb=["2-1"]))
        self.assertEqual(out, [(120, ["reconfigure"]), (300, ["restart", "usb_reset"])])
        # only Tailscale is offline: the local network works and is left alone
        out, _ = self.run_outage(330, obs(path_ok=True, ts="down", stuck_usb=["2-1"]))
        self.assertEqual(out, [(300, ["ts_restart"])])

    def test_which_usb_adapters_are_stuck(self):
        hung, good = {"ok": False, "usb": "2-1"}, {"ok": True, "usb": "2-1"}
        self.assertEqual(ng.stuck_usb({"wlan0": {"carrier": False}}, {"wlan0": hung}, {}, "ok"), ["2-1"])
        self.assertEqual(ng.stuck_usb({"wlan0": {"carrier": True}}, {"wlan0": hung}, {}, "ok"), [])   # no address: not hung
        self.assertEqual(ng.stuck_usb({"wlan0": {"carrier": False}}, {"wlan0": good}, {}, "ok"), [])
        self.assertEqual(ng.stuck_usb({"wlan0": {"carrier": False}}, {"wlan0": {"ok": False, "usb": ""}}, {}, "ok"), [])
        gone = {"iface": "wlan0", "usb": "2-1"}     # its interface vanished, with and without treehouse's Wi-Fi config
        self.assertEqual(ng.stuck_usb({}, {"wlan0": hung}, gone, "no_netdev"), ["2-1"])
        self.assertEqual(ng.stuck_usb({}, {}, gone, "no_netdev"), ["2-1"])

    def test_one_that_reconnected_meanwhile_isnt_replugged(self):
        for carrier, want in ((False, ["2-1"]), (True, [])):
            done = []
            links = {"wlan0": {"carrier": carrier, "usb": {"usb": "2-1"}}, "eno1": {"carrier": False, "usb": None}}
            with mock.patch.multiple(ng, physical_links=lambda: links, usb_reset=done.append, run=lambda *a: (0, "")):
                ng.act("usb_reset", {"links": links, "stuck_usb": ["2-1"]})
            self.assertEqual(done, want)

    def test_failed_online_check_runs_again_once_the_network_works(self):
        unit, ran, failed = ng.ONLINE_UNITS[0], [], [True]

        def run(cmd, timeout=30):
            if cmd[1] == "start":
                ran.append(cmd)
            return 0, f"{unit} loaded failed failed Wait\n" if failed[0] and cmd[1] == "list-units" else ""
        with mock.patch.object(ng, "run", run):
            st = {"down_since": 900}
            self.assertEqual(ng.recheck_online(st, 1000), [])       # still offline: the failure is true
            st["down_since"] = None
            self.assertEqual(ng.recheck_online(st, 10_000), [unit])
            self.assertEqual(ng.recheck_online(st, 10_060), [])     # fails all the same: not every minute
            self.assertEqual(ng.recheck_online(st, 13_600), [unit])
            failed[0] = False
            self.assertEqual(ng.recheck_online(st, 13_660), [])
            self.assertNotIn("online_retry", st)
        self.assertEqual(ran, [["systemctl", "start", "--no-block", unit]] * 2)

    def test_dongle_gone_from_usb_gets_no_usb_reset(self):
        out, _ = self.run_outage(330, obs(path_ok=False, ts="down", dongle_state="gone"))
        self.assertEqual(out, [(120, ["reconfigure"]), (300, ["restart"])])

    def test_threshold_zero_turns_a_step_off(self):
        st, got = {"boot_id": "b1"}, []
        for t in range(0, 600, 30):
            acts, st = ng.decide(obs(path_ok=False, ts="down"), st, 10_000 + t, dict(CFG, t1=0, t3=0))
            got += names(acts)
        self.assertEqual(got, ["restart"])

    def test_config_reads_thresholds(self):
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "c.conf")
            write(conf, "NET_GUARD_RECONFIGURE_MIN=1\nNET_GUARD_REBOOT_MIN=0.5\nNET_GUARD_REBOOT_EVERY_HOURS=x\n")
            old = ng.sb.load_config
            ng.sb.load_config = lambda path=conf: old(conf)
            try:
                c = ng.config()
            finally:
                ng.sb.load_config = old
        self.assertEqual((c["t1"], c["t2"], c["t3"], c["reboot_every"], c["on"]), (60, 300, 30, 6 * 3600, True))


class Spares(unittest.TestCase):
    """A Wi-Fi adapter that hangs beside one that works: the machine is online, so nothing else notices."""
    GOOD, HUNG = {"ok": True, "usb": ""}, {"ok": False, "usb": "2-1"}

    def run_for(self, seconds, o, st=None, start=10_000):
        st, got = dict(st or {"boot_id": "b1"}), []
        for t in range(0, seconds + 1, 60):
            acts, st = ng.decide_spares(o, st, start + t, CFG)
            got += [(t // 60, name, iface) for name, iface, _ in acts]
        return got, st

    def test_restarted_then_replugged_three_times_then_left(self):
        o = obs(wifi={"wlan0": self.GOOD, "wlan1": self.HUNG})
        got, st = self.run_for(5 * 3600, o)
        self.assertEqual([g for g in got if g[1] == "spare_reset"], [(m, "spare_reset", "wlan1") for m in (10, 40, 70)])
        self.assertEqual(got[0], (5, "wifi_fix", "wlan1"))
        self.assertNotIn("wlan0", [g[2] for g in got])
        acts, st = ng.decide_spares(obs(wifi={"wlan0": self.GOOD, "wlan1": self.GOOD}), st, 30_000, CFG)
        self.assertEqual([a[0] for a in acts], ["spare_back"])
        for t in range(30_000, 30_000 + 3660, 60):
            _, st = ng.decide_spares(obs(wifi={"wlan1": self.GOOD}), st, t, CFG)
        self.assertEqual(st["spares"]["wlan1"], {"worked": 33_600})      # worked for an hour: it starts afresh

    def test_one_that_hangs_again_and_again_isnt_replugged_for_ever(self):
        def day(works_for):
            """A day of an adapter that hangs until it is re-plugged, and again `works_for` minutes later."""
            st, resets, works_until = {"boot_id": "b1"}, 0, 0
            for minute in range(24 * 60):
                ok = minute < works_until
                acts, st = ng.decide_spares(obs(wifi={"wlan0": self.GOOD, "wlan1": self.GOOD if ok else self.HUNG}),
                                            st, 10_000 + minute * 60, CFG)
                if "spare_reset" in [a[0] for a in acts]:
                    resets, works_until = resets + 1, minute + 1 + works_for
            return resets
        self.assertEqual(day(2), 3)             # never steady: three tries, then it is left and reported
        self.assertGreater(day(120), 5)         # two good hours each time: every hang is a new one

    def test_only_its_own_supplicant_is_restarted(self):
        ran = []
        with mock.patch.multiple(ng, WPA_CONF=__file__, run=lambda cmd, t=30: ran.append(cmd) or (0, "")):
            ng.act_spare("wifi_fix", "wlan1", {"wifi": {"wlan0": self.GOOD, "wlan1": self.HUNG}})
        self.assertIn(["systemctl", "restart", "sharedbox-wifi@wlan1.service"], ran)
        self.assertFalse([c for c in ran if "wlan0" in " ".join(c) or c[:2] == ["networkctl", "reload"]])

    def test_an_adapter_that_isnt_usb_is_only_restarted(self):
        got, _ = self.run_for(3600, obs(wifi={"wlan0": self.GOOD, "wlan1": {"ok": False, "usb": ""}}))
        self.assertEqual({g[1] for g in got}, {"wifi_fix"})

    def test_nothing_while_the_machine_is_offline_or_on_standby(self):
        o = obs(path_ok=False, ts="down", wifi={"wlan0": self.HUNG})
        self.assertEqual(self.run_for(3600, o)[0], [])
        o = obs(wifi={"wlan0": self.HUNG})
        self.assertEqual(self.run_for(3600, o, {"boot_id": "b1", "wifi_standby": {"on": True}})[0], [])

    def reset(self, routes, answers, carrier="0", usb={}):
        done = []
        with mock.patch.multiple(ng, default_routes=lambda: [{"dev": d, "gateway": "192.0.2.1"} for d in routes],
                                 gateway_answers=lambda gw, dev: dev in answers, read=lambda p, d="": carrier,
                                 usb_of=lambda d: usb.get(d), usb_reset=lambda u: done.append(u) or True):
            ng.act_spare("spare_reset", "wlan1", {"wifi": {"wlan1": self.HUNG}})
        return done

    def test_never_the_adapter_that_carries_the_traffic(self):
        self.assertEqual(self.reset(["wlan0"], ["wlan0"]), ["2-1"])
        self.assertEqual(self.reset(["wlan0"], []), [])                         # the other link went away meanwhile
        self.assertEqual(self.reset(["wlan0"], ["wlan0"], carrier="1"), [])     # it is connected again
        self.assertEqual(self.reset(["wlan0", "wlan1"], ["wlan0", "wlan1"]), [])
        self.assertEqual(self.reset(["eth0"], ["eth0"], usb={"eth0": {"usb": "2-1"}}), [])   # the same USB device

    def test_which_adapters_should_be_connected(self):
        ln = lambda ok, usb="": {"gw_ok": ok, "carrier": ok, "ipv4": [], "usb": {"usb": usb} if usb else None}  # noqa: E731
        links = {"wlan0": ln(True), "wlan1": ln(False, "2-1"), "wlan2": ln(False)}
        with mock.patch.object(ng, "radio_off", lambda n: n == "wlan2"):        # switched off: not a spare that is down
            self.assertEqual(ng.wifi_state(links, {}, "ok"), {"wlan0": self.GOOD, "wlan1": self.HUNG})
            self.assertEqual(ng.wifi_state({"wlan0": ln(True)}, {"iface": "wlan1", "usb": "2-1"}, "no_netdev")["wlan1"], self.HUNG)

    def test_one_that_stays_down_becomes_a_problem(self):
        health = load("sbhealth_spare", os.path.join(LIB, "sharedbox-health"))
        import sbproblems
        good = obs(wifi={"wlan0": self.GOOD, "wlan1": self.GOOD})
        o = obs(wifi={"wlan0": self.GOOD, "wlan1": self.HUNG})
        _, st = self.run_for(60, good)
        said = {}
        for minutes in (10, 60):
            _, down = self.run_for(minutes * 60, o, st, 20_000)
            now = 20_000 + minutes * 60
            said[minutes] = [m for _, m in health.spare_problems(dict(down, checked=now), now)]
        self.assertEqual(said[10], [])
        self.assertIn("wlan1 for 1.0 h", said[60][0])
        self.assertTrue(health.AGENT_TOO.match(said[60][0]))
        self.assertEqual(sbproblems.classify(said[60][0], "birchbox", "ada")["kind"], "spare-wifi")
        _, st = self.run_for(7200, o)       # one that never worked here isn't a loss
        self.assertEqual(health.spare_problems(dict(st, checked=17_200), 17_200), [])


class Parsing(unittest.TestCase):
    def test_physical_links_and_usb(self):
        with tempfile.TemporaryDirectory() as d:
            usb = os.path.join(d, "devices/pci0000:00/0000:00:14.0/usb3/3-6")
            write(os.path.join(usb, "idVendor"), "0bda\n")
            write(os.path.join(usb, "idProduct"), "b812\n")
            os.makedirs(os.path.join(usb, "3-6:1.0"))
            pci = os.path.join(d, "devices/pci0000:00/0000:00:1f.6")
            os.makedirs(pci)
            net = os.path.join(d, "class/net")
            for name, dev, flags, carrier in (("wlx1", os.path.join(usb, "3-6:1.0"), "0x1003", "1"),
                                              ("eno1", pci, "0x1002", "")):
                os.makedirs(os.path.join(net, name))
                os.symlink(dev, os.path.join(net, name, "device"))
                write(os.path.join(net, name, "flags"), flags)
                write(os.path.join(net, name, "carrier"), carrier)
            os.makedirs(os.path.join(net, "wlx1", "wireless"))
            os.makedirs(os.path.join(net, "tailscale0"))   # virtual: no device link
            links = ng.physical_links(net)
        self.assertEqual(sorted(links), ["eno1", "wlx1"])
        self.assertEqual((links["wlx1"]["kind"], links["wlx1"]["admin_up"], links["wlx1"]["carrier"]),
                         ("wifi", True, True))
        self.assertEqual(links["wlx1"]["usb"]["usb"], "3-6")
        self.assertEqual(links["wlx1"]["usb"]["id"], "0bda:b812")
        self.assertEqual((links["eno1"]["kind"], links["eno1"]["admin_up"], links["eno1"]["usb"]),
                         ("wired", False, None))

    def test_pkg_busy(self):
        with tempfile.TemporaryDirectory() as d:
            write(os.path.join(d, "123/comm"), "bash\n")
            self.assertFalse(ng.pkg_busy(d))
            write(os.path.join(d, "456/comm"), "dpkg\n")
            self.assertTrue(ng.pkg_busy(d))
            os.remove(os.path.join(d, "456/comm"))
            # unattended-upgrades.service's shutdown helper runs from boot to shutdown: not an install
            write(os.path.join(d, "77/comm"), "unattended-upgr\n")
            write(os.path.join(d, "77/cmdline"), "/usr/bin/python3\0/usr/share/unattended-upgrades/"
                                                 "unattended-upgrade-shutdown\0--wait-for-signal\0")
            self.assertFalse(ng.pkg_busy(d))
            write(os.path.join(d, "78/comm"), "unattended-upgr\n")   # the real run (same truncated comm)
            write(os.path.join(d, "78/cmdline"), "/usr/bin/python3\0/usr/bin/unattended-upgrade\0")
            self.assertTrue(ng.pkg_busy(d))

    def test_describe(self):
        o = obs(path_ok=False, ts="down", dongle_state="no_netdev", dongle={"usb": "3-6"}, wifi_conf="treehouse")
        o["links"] = {"eno1": {"kind": "wired", "admin_up": True, "carrier": False},
                      "eno2": {"kind": "wired", "admin_up": False, "carrier": False},
                      "enp3": {"kind": "wired", "admin_up": True, "carrier": True, "ipv4": ["10.0.0.5"],
                               "routes": [{"gateway": "10.0.0.1"}], "gw_ok": False}}
        text = ng.describe(o)
        for want in ("eno1: no cable", "eno2: switched off", "gateway 10.0.0.1 not answering",
                     "dongle on USB 3-6 has no network interface", "tailscale: down"):
            self.assertIn(want, text)


class TelemetryHook(unittest.TestCase):
    def entry(self, msg):
        return {"MESSAGE": msg, "__REALTIME_TIMESTAMP": "1700000000000000", "SYSLOG_IDENTIFIER": "sharedbox-netguard"}

    def test_actions_become_events(self):
        ev = T.journal_event(self.entry("net-guard: reboot [down 1230s] no working network for 20 min: eno1: no "
                                        "cable"))
        self.assertEqual((ev["kind"], ev["unit"], ev["value"]), ("net_guard", "reboot", 1230))
        self.assertIn("eno1: no cable", ev["detail"])
        self.assertIn("after 20 min down", T.event_text(ev))
        ev = T.journal_event(self.entry("net-guard: wifi_fix wlx1: no link"))
        self.assertEqual((ev["unit"], ev["value"]), ("wifi_fix", None))
        self.assertIsNone(T.journal_event(self.entry("net-guard: down [down 0s] eno1: no cable")))
        self.assertIn("net-guard: ", T.JOURNAL_PATTERN)


class TuneChecks(unittest.TestCase):
    def status(self, **kw):
        s = {"timer": True, "on": True, "wifi": "treehouse", "state": {},
             "links": {"eno1": {"kind": "wired", "carrier": True, "ipv4": ["10.0.0.5"], "metric": 100},
                       "wlx1": {"kind": "wifi", "carrier": True, "ipv4": ["10.0.0.6"], "metric": 600}}}
        s.update(kw)
        return s

    def by_name(self, res):
        return {r["name"]: r for r in res}

    def test_all_good(self):
        res = tune.check_netguard(self.status())
        self.assertTrue(all(r["ok"] for r in res), res)
        self.assertIn("cable preferred over Wi-Fi", self.by_name(res))
        lines = "\n".join(tune.network_lines(self.status()))
        self.assertIn("Wi-Fi config: any USB dongle", lines)
        self.assertIn("route metric 600", lines)

    def test_wake_on_lan_findings(self):
        s = self.status()
        s["state"] = {"wol": {"eno1": "failed"}, "peers": {"b": {"mac": "aa:bb:cc:dd:ee:ff"}, "c": {}}}
        res = self.by_name(tune.check_netguard(s))
        self.assertFalse(res["Wake-on-LAN on the network port"]["ok"])
        self.assertIn("can wake b", res["machines wake each other"]["now"])
        s["state"]["wol"] = {"eno1": "on"}
        self.assertTrue(self.by_name(tune.check_netguard(s))["Wake-on-LAN on the network port"]["ok"])
        s["wake"] = False
        self.assertNotIn("machines wake each other", self.by_name(tune.check_netguard(s)))

    def test_wifi_preferred_is_flagged(self):
        s = self.status()
        s["links"]["eno1"]["metric"] = 700
        self.assertFalse(self.by_name(tune.check_netguard(s))["cable preferred over Wi-Fi"]["ok"])

    def test_recent_reboot_and_last_action_shown(self):
        st = {"last_reboot": {"ts": 1_000_000, "reason": "no working network for 20 min"},
              "last_action": {"ts": 1_000_000, "action": "reboot", "detail": "no working network for 20 min"}}
        r = self.by_name(tune.check_netguard(self.status(state=st), now=1_000_000 + 3600))
        self.assertIn("no working network", r["net-guard rebooted the box"]["now"])
        self.assertEqual(r["net-guard rebooted the box"]["kind"], "owner")
        self.assertIn("last action", "\n".join(tune.network_lines(self.status(state=st))))
        r = self.by_name(tune.check_netguard(self.status(state=st), now=1_000_000 + 8 * 86400))
        self.assertNotIn("net-guard rebooted the box", r)

    def test_not_running(self):
        r = self.by_name(tune.check_netguard(self.status(timer=False)))
        self.assertFalse(r["net-guard (brings the network back by itself)"]["ok"])
        r = self.by_name(tune.check_netguard(self.status(timer=False, on=False)))
        self.assertTrue(r["net-guard (brings the network back by itself)"]["ok"])


class Shipped(unittest.TestCase):
    def read(self, *p):
        with open(os.path.join(ROOT, *p)) as f:
            return f.read()

    def test_udev_rule_any_wifi_interface(self):
        rule = [ln for ln in self.read("etc", "udev-wifi.rules").splitlines() if ln and not ln.startswith("#")]
        self.assertEqual(len(rule), 1)
        self.assertIn('ENV{DEVTYPE}=="wlan"', rule[0])
        self.assertIn('ACTION!="remove"', rule[0])
        self.assertIn("sharedbox-wifi@$name.service", rule[0])
        self.assertNotIn("wlx", rule[0])

    def test_wifi_network_matches_by_type_with_higher_metric(self):
        text = self.read("nix", "parts", "network.nix").split('"80-sharedbox-wifi" = {', 1)[1].split("\n      };", 1)[0]
        self.assertIn('Name = "wl*"', text)
        self.assertEqual(text.count("RouteMetric = 600"), 2)
        self.assertNotIn("MACAddress", text)

    def test_wifi_unit_follows_the_device(self):
        text = self.read("systemd", "sharedbox-wifi@.service")
        self.assertIn("BindsTo=sys-subsystem-net-devices-%i.device", text)
        self.assertIn("Restart=always", text)
        self.assertIn("ConditionPathExists=/etc/sharedbox/wifi/wpa_supplicant.conf", text)

    def test_timer_every_60s(self):
        self.assertIn("OnUnitActiveSec=60s", self.read("systemd", "sharedbox-netguard.timer"))

    def test_install(self):
        inst = self.read("install.sh")
        self.assertIn("sharedbox-netguard sharedbox-wifi-guard; do", inst)
        self.assertIn("sharedbox-netguard.timer", inst)

    def test_conf_documents_thresholds(self):
        conf = self.read("etc", "sharedbox.conf")
        for k in ng.DEFAULTS:
            self.assertIn(f"#{k}={ng.DEFAULTS[k]}", conf)


class PeerWake(unittest.TestCase):
    """Machines wake each other: learn a peer's LAN MAC while it's online, send magic packets once it's gone."""
    CFG = {"wake": True, "wake_after": 180.0}
    NETS = [("eno1", __import__("ipaddress").ip_network("10.0.0.0/24"), "10.0.0.255")]

    def setUp(self):
        self.sent = []
        self.orig = ng.learn_peer
        ng.learn_peer = lambda addrs, subnets: ("10.0.0.5", "aa:bb:cc:dd:ee:ff", "eno1", "10.0.0.255") \
            if any(a.startswith("10.0.0.") for a in addrs) else None

    def tearDown(self):
        ng.learn_peer = self.orig

    def tick(self, st, now, online, addrs=("10.0.0.5",)):
        peers = {"other": {"online": online, "addrs": list(addrs)}}
        return ng.wake_pass(st, self.CFG, now, peers=peers, subnets=self.NETS,
                            send=lambda *a: self.sent.append((now,) + a))

    def test_learns_then_wakes_on_a_schedule(self):
        st = {}
        self.tick(st, 0, True)
        self.assertEqual(st["peers"]["other"]["mac"], "aa:bb:cc:dd:ee:ff")
        self.tick(st, 60, False)                 # just went away: wait
        self.tick(st, 200, False)                # 140 s offline: still waiting
        self.assertEqual(self.sent, [])
        out = self.tick(st, 260, False)          # 200 s: first packet
        self.assertEqual(self.sent, [(260, "aa:bb:cc:dd:ee:ff", "eno1", "10.0.0.255")])
        self.assertIn("Wake-on-LAN", out[0][1])
        self.tick(st, 320, False)                # within 5 min: no repeat
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.tick(st, 560, False), [])   # repeats quietly
        self.assertEqual(len(self.sent), 2)
        out = self.tick(st, 600, True)
        self.assertIn("back online", out[0][1])
        self.assertNotIn("offline_since", st["peers"]["other"])

    def test_never_wakes_what_it_never_saw_on_the_lan(self):
        st = {}
        self.tick(st, 0, True, addrs=("203.0.113.9",))    # online, but not on our LAN
        self.tick(st, 1000, False)
        self.assertEqual(self.sent, [])
        self.tick(st, 0, False)                            # unknown, offline from the start
        self.assertEqual(self.sent, [])

    def test_quiet_while_own_network_is_down_or_off(self):
        st = {}
        self.tick(st, 0, True)
        st["down_since"] = 100
        self.tick(st, 1000, False)
        self.assertEqual(self.sent, [])
        st["down_since"] = None
        self.CFG = dict(self.CFG, wake=False)
        self.tick(st, 2000, False)
        self.assertEqual(self.sent, [])

    def test_magic_packet(self):
        pkt = ng.magic_packet("AA:BB:CC:DD:EE:FF")
        self.assertEqual(len(pkt), 102)
        self.assertEqual(pkt[:6], b"\xff" * 6)
        self.assertEqual(pkt[6:12], bytes.fromhex("aabbccddeeff"))
        with self.assertRaises(ValueError):
            ng.magic_packet("aa:bb")

    def test_neighbour_lookup(self):
        orig = ng.run
        table = {"10.0.0.5": "10.0.0.5 dev eno1 lladdr AA:BB:CC:DD:EE:FF REACHABLE",
                 "2001:db8::5": "2001:db8::5 dev eno1 lladdr 11:22:33:44:55:66 STALE",
                 "10.0.0.6": "10.0.0.6 dev eno1 FAILED"}
        ng.run = lambda cmd, timeout=30: (0, table.get(cmd[4], "")) if cmd[:2] == ["ip", "neigh"] else (0, "")
        try:
            self.assertEqual(ng.neigh_mac("10.0.0.5", "eno1"), "aa:bb:cc:dd:ee:ff")
            self.assertIsNone(ng.neigh_mac("10.0.0.6", "eno1"))
            import ipaddress
            nets = [("eno1", ipaddress.ip_network("10.0.0.0/24"), "10.0.0.255"),
                    ("eno1", ipaddress.ip_network("2001:db8::/64"), "10.0.0.255")]
            self.assertEqual(self.orig(["[2001:db8::5]"], nets), ("2001:db8::5", "11:22:33:44:55:66", "eno1",
                                                                 "10.0.0.255"))
            self.assertIsNone(self.orig(["192.0.2.1"], nets))
        finally:
            ng.run = orig

    def test_only_treehouse_machines_count(self):
        import json as _json
        status = {"Peer": {"a": {"TailscaleIPs": ["100.64.0.2"], "Online": False, "CurAddr": "",
                                 "Addrs": ["10.0.0.5:41641"]},
                           "b": {"TailscaleIPs": ["100.64.0.9"], "Online": False, "Addrs": ["10.0.0.7:41641"]}}}
        orig_run, orig_which = ng.run, ng.shutil.which
        ng.run = lambda cmd, timeout=30: (0, _json.dumps(status))
        ng.shutil.which = lambda x: "/usr/bin/" + x
        try:
            peers = ng.fleet_peers({"me": "100.64.0.1", "other": "100.64.0.2"})
        finally:
            ng.run, ng.shutil.which = orig_run, orig_which
        self.assertEqual(peers, {"other": {"online": False, "addrs": ["10.0.0.5"]}})



if __name__ == "__main__":
    unittest.main()
