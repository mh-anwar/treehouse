"""Wi-Fi standby while a cable works: the cable verdict, the guard's lease checks, net-guard's standby state machine
(entry after a stable cable, hysteresis and back-off, Tailscale, settings, restarts, a stale or vanished lease),
the radios / lease / saved-state handling on a fake sysfs, the guard's check, the tick's order (Wi-Fi back before any
repair), `box tune`'s wording and the shipped units. Stdlib only, no root, no network.
    python3 -m unittest tests.test_wifi_standby -v"""

import importlib.machinery
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


g = load("sbwifiguard_test", os.path.join(LIB, "sharedbox-wifi-guard"))
ng = load("sbnetguard_standby_test", os.path.join(LIB, "sharedbox-netguard"))
tune = load("sbtune_standby_test", os.path.join(LIB, "sharedbox-tune"))

CFG = {"on": True, "t1": 120.0, "t2": 300.0, "t3": 1200.0, "reboot_every": 6 * 3600.0, "standby": "auto",
       "standby_after": 120.0}
RADIO = {"id": "rfkill1", "phy": "phy0", "soft": False, "hard": False, "ifaces": ["wlp2s0"]}


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)


def obs(wired=True, ts="ok", lease=None, radios=None, **kw):
    o = {"wired_ok": wired, "wired_why": "cable on eno1 works" if wired else "eno1: no cable", "path_ok": True,
         "ts": ts, "wifi_conf": "treehouse", "radios": [dict(RADIO)] if radios is None else radios,
         "lease": lease, "ended": None, "boot_id": "b1", "guard_ok": True}
    o.update(kw)
    return o


def lease(boot="b1", since=1000, renewed=None):
    return {"since": since, "renewed": renewed or since, "boot_id": boot, "why": "x"}


class WiredVerdict(unittest.TestCase):
    def link(self, **kw):
        d = {"name": "eno1", "carrier": True, "ipv4": ["10.0.0.5"], "routes": [{"gateway": "10.0.0.1", "ok": True}]}
        d.update(kw)
        return d

    def test_works(self):
        self.assertEqual(g.wired_verdict([self.link()]), (True, "cable on eno1 works"))

    def test_link_up_is_not_enough(self):
        for kw, why in ((dict(carrier=False), "no cable"), (dict(ipv4=[]), "no address"),
                        (dict(routes=[]), "no default route"),
                        (dict(routes=[{"gateway": "10.0.0.1", "ok": False}]), "gateway 10.0.0.1 not answering")):
            ok, detail = g.wired_verdict([self.link(**kw)])
            self.assertFalse(ok, kw)
            self.assertEqual(detail, f"eno1: {why}")

    def test_any_working_port_counts(self):
        ok, detail = g.wired_verdict([self.link(name="eno1", carrier=False), self.link(name="enp3s0")])
        self.assertTrue(ok)
        self.assertIn("enp3s0", detail)

    def test_no_wired_port(self):
        self.assertEqual(g.wired_verdict([]), (False, "no wired port"))


class LeaseReason(unittest.TestCase):
    def test_reasons(self):
        self.assertIsNone(g.lease_reason(None, 2000, "b1", "auto"))
        self.assertIsNone(g.lease_reason(lease(renewed=1900), 2000, "b1", "auto"))
        self.assertEqual(g.lease_reason(lease(boot="b0"), 2000, "b1", "auto"), "the machine restarted")
        self.assertIn("turned off", g.lease_reason(lease(renewed=1990), 2000, "b1", "off"))
        self.assertIn("hasn't confirmed", g.lease_reason(lease(renewed=1000), 1000 + g.LEASE_S + 1, "b1", "auto"))
        self.assertIsNone(g.lease_reason(lease(renewed=1000), 1000 + g.LEASE_S - 1, "b1", "auto"))
        self.assertIn("clock went back", g.lease_reason(lease(renewed=5000), 4000, "b1", "auto"))

    def test_tailscale_verdict_odd_output(self):
        for out in ("null", "[]", "42", '"Running"', json.dumps({"BackendState": "Running"}),
                    json.dumps({"BackendState": "Running", "Self": None}),
                    json.dumps({"BackendState": "Running", "Self": {}}),
                    json.dumps({"BackendState": "Running", "Self": {"Online": "yes"}}),
                    json.dumps({"BackendState": ["Running"]})):
            ok, detail = g.tailscale_verdict(0, out)
            self.assertFalse(ok, out)
        self.assertEqual(g.tailscale_verdict(0, json.dumps({"BackendState": "Running"})), (False, "Tailscale is offline"))

    def test_lease_reason_odd_records(self):
        for lz in ({"boot_id": "b1", "renewed": "x"}, {"boot_id": "b1", "renewed": [1]},
                   {"boot_id": "b1", "renewed": {"a": 1}}, {"boot_id": "b1"}):
            self.assertEqual(g.lease_reason(lz, 2000, "b1", "auto"), "the standby record is unreadable", lz)
        self.assertEqual(g.lease_reason(["x"], 2000, "b1", "auto"), "the standby record is unreadable")

    def test_json_list(self):
        self.assertEqual(g.json_list(0, '[{"a": 1}, 2, "x", null]'), [{"a": 1}])
        for rc, out in ((0, "null"), (0, "{}"), (0, "nonsense"), (1, "[{}]"), (0, None)):
            self.assertEqual(g.json_list(rc, out), [])

    def test_standby_mode_agrees_with_netguard(self):
        for v, want in (("off", "off"), ("off # trial", "off"), ("'OFF'", "off"), ('"0"', "off"), ("auto", "auto"),
                        ("", "auto"), ("auto # off later", "auto")):
            self.assertEqual(g.standby_mode(v), want, v)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(g, "CONF", os.path.join(d, "c")):
            write(g.CONF, "WIFI_STANDBY=off   # testing\n")
            self.assertEqual(g.setting(), "off")
            import sbcommon
            self.assertEqual(ng.wifiguard().standby_mode(sbcommon.load_config(g.CONF)["WIFI_STANDBY"]), "off")

    def test_tailscale_verdict(self):
        ok = json.dumps({"BackendState": "Running", "Self": {"Online": True}})
        self.assertEqual(g.tailscale_verdict(0, ok), (True, "Tailscale online"))
        for rc, out, want in ((0, json.dumps({"BackendState": "Running", "Self": {"Online": False}}),
                               "Tailscale is offline"),
                              (0, json.dumps({"BackendState": "NeedsLogin"}), "Tailscale is NeedsLogin"),
                              (0, json.dumps({"BackendState": "Stopped"}), "Tailscale is Stopped"),
                              (1, "failed to connect to local tailscaled", "Tailscale isn't answering"),
                              (127, "No such file or directory", "Tailscale isn't answering")):
            self.assertEqual(g.tailscale_verdict(rc, out), (False, want), out)

    def test_setting(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(g, "CONF", os.path.join(d, "c")):
            self.assertEqual(g.setting(), "auto")          # no file: default
            for text, want in (("WIFI_STANDBY=off\n", "off"), ("WIFI_STANDBY = 'OFF'\n", "off"),
                               ("WIFI_STANDBY=off\nWIFI_STANDBY=auto\n", "auto"),     # the last line wins
                               ("WIFI_STANDBY=auto\nWIFI_STANDBY=off\n", "off"),
                               ("WIFI_STANDBY=0\n", "off"), ("WIFI_STANDBY=auto\n", "auto"),
                               ("#WIFI_STANDBY=off\n", "auto"), ("WIFI_STANDBY_AFTER_MIN=5\n", "auto")):
                write(g.CONF, text)
                self.assertEqual(g.setting(), want, text)


class DecideStandby(unittest.TestCase):
    def ticks(self, seconds, o, st=None, start=10_000, step=60):
        """A tick every `step` s; the lease follows what the actions would do. Returns [(t, names)], state."""
        st = dict(st or {})
        out = []
        cur = o.get("lease")
        for t in range(0, seconds + 1, step):
            acts, st = ng.decide_standby(dict(o, lease=cur), st, start + t, CFG)
            for name, _ in acts:
                if name == "wifi_standby":
                    cur = lease(since=start + t)
                elif name == "wifi_resume":
                    cur = None
            if acts:
                out.append((t, [a for a, _ in acts]))
        return out, st

    def test_standby_after_two_minutes_of_working_cable(self):
        out, st = self.ticks(180, obs())
        self.assertEqual(out[0], (120, ["wifi_standby"]))
        self.assertEqual(out[1], (180, ["wifi_hold"]))
        self.assertTrue(st["wifi_standby"]["on"])

    def test_wifi_only_machine_never(self):
        out, st = self.ticks(3600, obs(wired=False))
        self.assertEqual(out, [])
        self.assertIsNone(st["wifi_standby"]["ok_since"])

    def test_needs_tailscale_and_a_gateway(self):
        self.assertEqual(self.ticks(3600, obs(ts="down"))[0], [])
        self.assertEqual(self.ticks(3600, obs(path_ok=False))[0], [])
        # Tailscale is the way in from outside: not installed, signed out or stopped -> no standby either
        self.assertEqual(self.ticks(3600, obs(ts="n/a"))[0], [])
        acts, _ = ng.decide_standby(obs(ts="n/a", lease=lease()), self.on_state(), 10_000, CFG)
        self.assertEqual(acts, [("wifi_resume", "Tailscale isn't running or signed in")])

    def test_needs_proof_the_checker_works(self):
        """Timer inactive or no fresh heartbeat (guard_ok False): no standby, and one in place is lifted."""
        self.assertEqual(self.ticks(3600, obs(guard_ok=False))[0], [])
        acts, st = ng.decide_standby(obs(guard_ok=False, lease=lease()), self.on_state(), 10_000, CFG)
        self.assertEqual(acts, [("wifi_resume", "the Wi-Fi standby check (sharedbox-wifi-guard) isn't running or "
                                                "hasn't finished one recently")])
        self.assertFalse(st["wifi_standby"]["on"])

    def test_tailscale_verdict_of_the_checker_is_used(self):
        # net-guard's own state says ok, the checker's stricter verdict (Self.Online missing) says no
        acts, _ = ng.decide_standby(obs(ts_ok=False, ts_why="Tailscale is offline", lease=lease()),
                                    self.on_state(), 10_000, CFG)
        self.assertEqual(acts, [("wifi_resume", "Tailscale is offline")])

    def test_one_bad_tick_restarts_the_wait(self):
        st = {}
        for t, o in ((0, obs()), (60, obs(wired=False)), (120, obs()), (180, obs())):
            acts, st = ng.decide_standby(o, st, 10_000 + t, CFG)
            self.assertEqual(acts, [], t)
        acts, st = ng.decide_standby(obs(), st, 10_000 + 240, CFG)
        self.assertEqual([a for a, _ in acts], ["wifi_standby"])

    def test_not_without_wifi_config_or_radio_or_when_off(self):
        self.assertEqual(self.ticks(600, obs(wifi_conf=""))[0], [])
        self.assertEqual(self.ticks(600, obs(radios=[]))[0], [])
        self.assertEqual(self.ticks(600, obs(radios=[dict(RADIO, hard=True)]))[0], [])
        self.assertEqual(self.ticks(600, obs(radios=[dict(RADIO, soft=True)]))[0], [])  # switched off by hand
        acts, _ = ng.decide_standby(obs(), {"wifi_standby": {"boot_id": "b1", "ok_since": 1}}, 10_000,
                                    dict(CFG, standby="off"))
        self.assertEqual(acts, [])

    def on_state(self):
        return {"wifi_standby": {"boot_id": "b1", "on": True, "since": 9000, "fallbacks": []}}

    def test_resume_when_cable_fails_tailscale_drops_or_setting_off(self):
        for o, want in ((obs(wired=False), "the cable stopped working: eno1: no cable"),
                        (obs(ts="down"), "Tailscale went offline"), (obs(path_ok=False), "no gateway answers")):
            acts, st = ng.decide_standby(dict(o, lease=lease()), self.on_state(), 10_000, CFG)
            self.assertEqual(acts, [("wifi_resume", want)])
            self.assertFalse(st["wifi_standby"]["on"])
            self.assertEqual(st["wifi_standby"]["fallbacks"], [10_000])
        acts, st = ng.decide_standby(obs(lease=lease()), self.on_state(), 10_000, dict(CFG, standby="off"))
        self.assertEqual(acts, [("wifi_resume", "Wi-Fi standby is turned off in the settings")])
        self.assertEqual(st["wifi_standby"]["fallbacks"], [])   # a setting isn't a failure

    def test_guard_lifted_it(self):
        o = obs(lease=None, ended={"ts": 9990, "why": "the cable stopped working: eno1: no cable", "by": "guard"})
        acts, st = ng.decide_standby(o, self.on_state(), 10_000, CFG)
        self.assertEqual(acts, [("wifi_resumed", "the cable stopped working: eno1: no cable")])
        self.assertEqual(st["wifi_standby"]["fallbacks"], [10_000])
        o["ended"]["by"] = "hand"
        _, st = ng.decide_standby(o, self.on_state(), 10_000, CFG)
        self.assertEqual(st["wifi_standby"]["fallbacks"], [])

    def test_hold_while_good(self):
        acts, st = ng.decide_standby(obs(lease=lease()), self.on_state(), 10_000, CFG)
        self.assertEqual(acts, [("wifi_hold", "")])
        self.assertTrue(st["wifi_standby"]["on"])

    def test_backoff_after_failures(self):
        self.assertEqual([ng.standby_wait(CFG, [0] * n) for n in range(6)], [120, 600, 1800, 3600, 3600, 3600])
        self.assertEqual(ng.standby_wait(dict(CFG, standby_after=7200), [0, 0, 0]), 7200)   # never below the setting
        # one failure 1 h ago: the next standby waits 10 min of working cable
        st = {"wifi_standby": {"boot_id": "b1", "fallbacks": [10_000 - 3600]}}
        out, _ = self.ticks(900, obs(), st)
        self.assertEqual(out[0], (600, ["wifi_standby"]))
        # failures older than 6 h no longer count
        st = {"wifi_standby": {"boot_id": "b1", "fallbacks": [10_000 - 7 * 3600] * 3}}
        self.assertEqual(self.ticks(120, obs(), st)[0][0], (120, ["wifi_standby"]))

    def test_flapping_cable_settles(self):
        """Cable works 3 min, fails, works again...: the standby gets rarer instead of switching every few minutes."""
        st, standbys, t, cur = {}, [], 0, None
        for cycle in range(8):
            for _ in range(70):            # 70 min of working cable
                acts, st = ng.decide_standby(obs(lease=cur), st, 10_000 + t, CFG)
                if ("wifi_standby" in [a for a, _ in acts]):
                    standbys.append(t)
                    cur = lease(since=10_000 + t)
                t += 60
            acts, st = ng.decide_standby(obs(wired=False, lease=cur), st, 10_000 + t, CFG)
            cur = None
            t += 60
        gaps = [b - a for a, b in zip(standbys, standbys[1:])]
        self.assertEqual(len(standbys), 8)
        waits = [s - c * 71 * 60 for c, s in enumerate(standbys)]   # minutes of cable before each standby
        self.assertEqual(waits, [120, 600, 1800, 3600, 3600, 3600, 3600, 3600])
        self.assertTrue(all(gap > 0 for gap in gaps))

    def test_restart_forgets_standby(self):
        st = self.on_state()
        acts, st2 = ng.decide_standby(obs(boot_id="b2", lease=None), st, 10_000, CFG)
        self.assertEqual(acts, [])
        self.assertFalse(st2["wifi_standby"].get("on"))
        # a lease from before the restart that the guard didn't lift: lifted here
        acts, st2 = ng.decide_standby(obs(boot_id="b2", lease=lease(boot="b1")), st, 10_000, CFG)
        self.assertEqual(acts, [("wifi_resume", "the machine restarted")])
        # and the cable has to prove itself again: 2 min from the first tick after boot
        out, _ = self.ticks(120, obs(boot_id="b2"), st2, start=10_060)
        self.assertEqual(out, [(120, ["wifi_standby"])])

    def test_unknown_lease_adopted_or_lifted(self):
        acts, st = ng.decide_standby(obs(lease=lease()), {}, 10_000, CFG)
        self.assertEqual(acts, [("wifi_hold", "")])
        self.assertTrue(st["wifi_standby"]["on"])
        acts, st = ng.decide_standby(obs(wired=False, lease=lease()), {}, 10_000, CFG)
        self.assertEqual([a for a, _ in acts], ["wifi_resume"])

    def test_wifi_fix_skipped_on_standby(self):
        o = {"path_ok": True, "ts": "ok", "wifi_expected": True, "wifi_ok": False, "dongle_state": "",
             "pkg_busy": False, "boot_id": "b1"}
        st = {"boot_id": "b1", "wifi_down_since": 1, "wifi_standby": {"on": True}}
        acts, _ = ng.decide(o, st, 100_000, CFG)
        self.assertEqual(acts, [])
        st["wifi_standby"]["on"] = False
        acts, _ = ng.decide(o, st, 100_000, CFG)
        self.assertEqual([a for a, _ in acts], ["wifi_fix"])


class FakeSys(unittest.TestCase):
    """radios(), standby/renew/resume and systemd-rfkill's saved states on a fake sysfs and state dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.p = {k: os.path.join(d, v) for k, v in (
            ("SYS_RFKILL", "sys/class/rfkill"), ("SYS_NET", "sys/class/net"), ("SAVED_RFKILL", "saved"),
            ("LEASE", "state/wifi-standby.json"), ("ENDED", "state/wifi-standby-ended.json"), ("LOCK", "lock"),
            ("BOOT_ID", "boot_id"), ("WPA_CONF", "wpa.conf"), ("CONF", "sharedbox.conf"),
            ("HEARTBEAT", "run/heartbeat"), ("NETPLAN_UNITS", "run/generator.late"))}
        self.patches = [mock.patch.object(g, k, v) for k, v in self.p.items()]
        for x in self.patches:
            x.start()
        write(self.p["BOOT_ID"], "b1\n")
        self.add_radio("rfkill1", "phy0", "wlp2s0", "devices/pci0000:00/0000:02:00.0")
        dev = os.path.join(d, "sys/devices/bt/rfkill0")      # Bluetooth: never touched
        for k, v in (("type", "bluetooth"), ("name", "hci0"), ("soft", "0"), ("hard", "0")):
            write(os.path.join(dev, k), v + "\n")
        os.symlink(dev, os.path.join(self.p["SYS_RFKILL"], "rfkill0"))
        write(os.path.join(self.p["SAVED_RFKILL"], "pci-0000:02:00.0:wlan"), "0\n")
        write(os.path.join(self.p["SAVED_RFKILL"], "pci-0000:00:14.0-usb-0:14:1.0:bluetooth"), "1\n")

    def tearDown(self):
        for x in self.patches:
            x.stop()
        self.tmp.cleanup()

    def add_radio(self, rid, phy, iface, devpath):
        d = self.tmp.name
        phydir = os.path.join(d, "sys", devpath, "ieee80211", phy)
        for k, v in (("type", "wlan"), ("name", phy), ("soft", "0"), ("hard", "0")):
            write(os.path.join(phydir, rid, k), v + "\n")
        os.makedirs(self.p["SYS_RFKILL"], exist_ok=True)
        os.symlink(os.path.join(phydir, rid), os.path.join(self.p["SYS_RFKILL"], rid))
        os.makedirs(os.path.join(self.p["SYS_NET"], iface), exist_ok=True)
        write(os.path.join(self.p["SYS_NET"], iface, "carrier"), "1\n")
        os.symlink(phydir, os.path.join(self.p["SYS_NET"], iface, "phy80211"))

    def soft(self, rid):
        with open(os.path.join(self.p["SYS_RFKILL"], rid, "soft")) as f:
            return f.read().strip()

    def test_radios_by_phy_not_name(self):
        rs = g.radios()
        self.assertEqual([(r["id"], r["phy"], r["ifaces"], r["soft"]) for r in rs],
                         [("rfkill1", "phy0", ["wlp2s0"], False)])

    def test_standby_renew_resume(self):
        done = g.standby("cable on eno1 works for 2 min")
        self.assertEqual([r["id"] for r in done], ["rfkill1"])
        self.assertEqual(self.soft("rfkill1"), "1")
        self.assertEqual(self.soft("rfkill0"), "0")           # Bluetooth untouched
        lz = g.read_lease()
        self.assertEqual(lz["boot_id"], "b1")
        # systemd-rfkill saves the block a moment later; every renewal writes it back
        write(os.path.join(self.p["SAVED_RFKILL"], "pci-0000:02:00.0:wlan"), "1\n")
        # a dongle plugged in while on standby is a new, unblocked radio: the renewal blocks it too
        self.add_radio("rfkill2", "phy1", "wlx00c0ca000001", "devices/usb1/1-3/1-3:1.0")
        again = g.renew()
        self.assertEqual([r["id"] for r in again], ["rfkill2"])
        self.assertEqual(self.soft("rfkill2"), "1")
        with open(os.path.join(self.p["SAVED_RFKILL"], "pci-0000:02:00.0:wlan")) as f:
            self.assertEqual(f.read().strip(), "0")
        with open(os.path.join(self.p["SAVED_RFKILL"], "pci-0000:00:14.0-usb-0:14:1.0:bluetooth")) as f:
            self.assertEqual(f.read().strip(), "1")            # not Wi-Fi: not ours
        rs = g.resume("the cable stopped working: eno1: no cable", "guard", quiet=True)
        self.assertEqual(sorted(r["id"] for r in rs), ["rfkill1", "rfkill2"])
        self.assertEqual((self.soft("rfkill1"), self.soft("rfkill2")), ("0", "0"))
        self.assertIsNone(g.read_lease())
        with open(self.p["ENDED"]) as f:
            ended = json.load(f)
        self.assertEqual((ended["by"], ended["why"]), ("guard", "the cable stopped working: eno1: no cable"))
        self.assertIsNone(g.renew())                            # lease gone: net-guard sees it next tick

    def test_hard_blocked_radio_left_alone(self):
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "hard"), "1\n")
        self.assertEqual(g.standby("x"), [])
        self.assertEqual(self.soft("rfkill1"), "0")

    def check(self, wired=(True, "cable on eno1 works"), ts=(True, "Tailscale online")):
        calls = []
        with mock.patch.object(g.os, "geteuid", return_value=0), \
                mock.patch.object(g, "check_wired", side_effect=lambda: calls.append(1) or wired), \
                mock.patch.object(g, "check_tailscale", side_effect=lambda: calls.append(2) or ts):
            g.cmd_check(None)
        return calls

    def test_check_without_lease_does_nothing(self):
        # Wi-Fi not run by treehouse, never on standby, radio switched off by hand: nothing, not even pings
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "1\n")
        self.assertEqual(self.check(), [])
        self.assertEqual(self.soft("rfkill1"), "1")
        os.remove(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"))
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "0\n")
        self.assertEqual(self.check(), [])                 # nothing blocked: nothing to check

    def test_no_records_blocked_radio_dead_cable(self):
        """Treehouse runs the Wi-Fi, no lease and no ended file (both lost), a radio blocked: unblocked as soon as
        the cable doesn't work; with a working cable it is someone's choice and stays off."""
        write(self.p["WPA_CONF"], "network={}\n")
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "1\n")
        self.assertEqual(self.check(), [1])
        self.assertEqual(self.soft("rfkill1"), "1")
        with mock.patch.object(g, "log"):
            self.assertEqual(self.check(wired=(False, "eno1: no cable")), [1])
        self.assertEqual(self.soft("rfkill1"), "0")
        # netplan's Wi-Fi counts as treehouse's to watch too
        os.remove(self.p["WPA_CONF"])
        write(os.path.join(self.p["NETPLAN_UNITS"], "netplan-wpa-wlp2s0.service"), "[Unit]\n")
        self.assertTrue(g.wifi_managed())

    def test_checker_crash_leaves_wifi_on(self):
        g.standby("x")
        with mock.patch.object(g, "log") as lg:
            with mock.patch.object(g.os, "geteuid", return_value=0), \
                    mock.patch.object(g, "check_wired", side_effect=AttributeError("'list' object has no attribute")):
                self.assertEqual(g.cmd_check(None), 1)
        self.assertEqual(self.soft("rfkill1"), "0")
        self.assertIsNone(g.read_lease())
        self.assertFalse(os.path.exists(self.p["HEARTBEAT"]))       # no proof of a working check
        self.assertIn("check failed", lg.call_args_list[-1][0][0])
        # resume itself failing too: the sysfs fallback still unblocks; SystemExit is re-raised after unblocking
        g.standby("x")
        with mock.patch.object(g, "log"), mock.patch.object(g.os, "geteuid", return_value=0), \
                mock.patch.object(g, "check_wired", side_effect=SystemExit(3)), \
                mock.patch.object(g, "resume", side_effect=OSError("disk full")):
            with self.assertRaises(SystemExit):
                g.cmd_check(None)
        self.assertEqual(self.soft("rfkill1"), "0")

    def test_garbage_records_dont_crash_the_check(self):
        g.write_json(g.LEASE, {"renewed": "x", "since": [1], "boot_id": "b1"})
        with mock.patch.object(g, "log"):
            self.check()
        self.assertEqual(self.soft("rfkill1"), "0")
        self.assertEqual(g.read_json(g.ENDED)["why"], "the standby record is unreadable")
        g.write_json(g.ENDED, {"ts": "yesterday"})
        write(self.p["WPA_CONF"], "network={}\n")
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "1\n")
        with mock.patch.object(g, "log"):
            self.check(wired=(False, "eno1: no cable"))
        self.assertEqual(self.soft("rfkill1"), "0")

    def test_heartbeat(self):
        self.assertEqual(self.check(), [])
        self.assertTrue(g.heartbeat_fresh(__import__("time").time(), "b1"))
        hb = g.read_json(g.HEARTBEAT)
        self.assertFalse(g.heartbeat_fresh(hb["ts"] + g.HEARTBEAT_FRESH_S + 1, "b1"))   # stale
        self.assertFalse(g.heartbeat_fresh(hb["ts"] - 10, "b1"))                           # clock went back
        self.assertFalse(g.heartbeat_fresh(hb["ts"], "b2"))                                # another boot
        os.remove(g.HEARTBEAT)
        self.assertFalse(g.heartbeat_fresh(hb["ts"], "b1"))

    def test_stale_heartbeat_means_no_standby(self):
        self.check()
        now = g.read_json(g.HEARTBEAT)["ts"]
        with mock.patch.object(ng, "guard_timer_active", return_value=True):
            self.assertTrue(ng.guard_works(g, now + 10, "b1"))
            self.assertFalse(ng.guard_works(g, now + g.HEARTBEAT_FRESH_S + 5, "b1"))   # checker stopped finishing
        with mock.patch.object(ng, "guard_timer_active", return_value=False):
            self.assertFalse(ng.guard_works(g, now + 10, "b1"))                         # timer stopped
        acts, _ = ng.decide_standby(obs(guard_ok=ng.guard_works(g, now + 600, "b1")), {"wifi_standby": {
            "boot_id": "b1", "ok_since": 1}}, 10_000, CFG)
        self.assertEqual(acts, [])

    def hold_lock(self):
        import fcntl
        f = open(g.LOCK, "a+")
        fcntl.flock(f, fcntl.LOCK_EX)
        self.addCleanup(f.close)
        return f

    def test_unblock_comes_before_a_stuck_lock(self):
        g.standby("x")
        self.hold_lock()                      # something else holds the lock and never lets go
        seen = []
        real_enter = g.Locked.__enter__

        def enter(lk):
            seen.append(self.soft("rfkill1"))  # what the radio looks like when the lock is first tried
            return real_enter(lk)
        with mock.patch.object(g, "LOCK_WAIT_S", 0.3), mock.patch.object(g.Locked, "__enter__", enter), \
                mock.patch.object(g, "log"):
            done = g.resume("the cable stopped working", "guard")
        self.assertEqual(seen, ["0"])                            # unblocked before the lock was tried
        self.assertEqual([r["id"] for r in done], ["rfkill1"])
        self.assertIsNone(g.read_lease())                        # went on without the lock
        self.assertEqual(g.read_json(g.ENDED)["why"], "the cable stopped working")

    def test_standby_gives_up_on_a_busy_lock(self):
        self.hold_lock()
        with mock.patch.object(g, "LOCK_WAIT_S", 0.3):
            self.assertEqual(g.standby("x"), [])
            self.assertIsNone(g.renew())
        self.assertEqual(self.soft("rfkill1"), "0")              # nothing blocked
        self.assertIsNone(g.read_lease())

    def test_sigterm_runs_the_catch_all(self):
        import signal
        g.standby("x")
        before = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, before)

        def killed():
            os.kill(os.getpid(), signal.SIGTERM)                 # the unit's timeout, or `systemctl stop`
            return True, "x"
        with mock.patch.object(g, "log"), mock.patch.object(g.os, "geteuid", return_value=0), \
                mock.patch.object(g, "check_wired", side_effect=killed):
            with self.assertRaises(SystemExit) as cm:
                g.cmd_check(None)
        self.assertEqual(cm.exception.code, 128 + signal.SIGTERM)
        self.assertEqual(self.soft("rfkill1"), "0")
        self.assertIsNone(g.read_lease())
        self.assertFalse(os.path.exists(self.p["HEARTBEAT"]))

    def test_resume_writes_ended_before_removing_the_lease(self):
        g.standby("x")
        seen = []
        real = g.remove
        with mock.patch.object(g, "remove", side_effect=lambda p: seen.append(os.path.exists(g.ENDED)) or real(p)), \
                mock.patch.object(g, "log"):
            g.resume("x", "guard")
        self.assertEqual(seen, [True])

    def test_check_unblocks_a_restored_block_right_after_the_end(self):
        g.standby("x")
        with mock.patch.object(g, "log"):
            g.resume("the machine restarted", "guard")
            # systemd-rfkill restores the block it saved for a dongle that enumerated late
            write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "1\n")
            self.assertEqual(self.check(), [])
        self.assertEqual(self.soft("rfkill1"), "0")
        # long after the end, a blocked radio is someone's choice: left alone
        ended = g.read_json(g.ENDED)
        ended["ts"] -= g.RECHECK_AFTER_END_S + 1
        g.write_json(g.ENDED, ended)
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "1\n")
        self.check()
        self.assertEqual(self.soft("rfkill1"), "1")

    def test_check_keeps_standby_while_cable_works(self):
        g.standby("x")
        self.assertEqual(self.check(), [1, 2])
        self.assertEqual(self.soft("rfkill1"), "1")
        self.assertIsNotNone(g.read_lease())

    def test_check_lifts_standby(self):
        g.standby("x")
        with mock.patch.object(g, "log"):
            self.check(wired=(False, "eno1: no cable"))
        self.assertEqual(self.soft("rfkill1"), "0")
        self.assertIsNone(g.read_lease())

    def test_check_lifts_after_restart_and_unrenewed(self):
        for change in ("boot", "stale", "setting"):
            g.standby("x")
            if change == "boot":
                write(self.p["BOOT_ID"], "b2\n")
            elif change == "stale":
                lz = g.read_lease()
                lz["renewed"] -= g.LEASE_S + 10
                g.write_json(g.LEASE, lz)
            else:
                write(self.p["CONF"], "WIFI_STANDBY=off\n")
            with mock.patch.object(g, "log"):
                calls = self.check()
            self.assertEqual(calls, [], change)        # decided without pinging
            self.assertEqual(self.soft("rfkill1"), "0", change)
            write(self.p["BOOT_ID"], "b1\n")
            write(self.p["CONF"], "")

    def test_a_check_restarts_a_supplicant_that_doesnt_reconnect(self):
        g.standby("x")
        write(os.path.join(self.p["SYS_NET"], "wlp2s0", "carrier"), "0\n")
        write(self.p["WPA_CONF"], "network={}\n")
        ran = []
        fake = (lambda cmd, timeout=30: ran.append(cmd) or (0, ""))
        with mock.patch.object(g, "log"), mock.patch.object(g, "run", side_effect=fake):
            g.resume("the cable stopped working", "guard")
            self.assertEqual(ran, [])                          # resume never waits or restarts
            self.check()                                       # right after: too early
            self.assertEqual(ran, [])
            ended = g.read_json(g.ENDED)
            ended["ts"] -= g.CONNECT_WAIT_S
            g.write_json(g.ENDED, ended)
            self.check()
            self.assertIn(["systemctl", "restart", "--no-block", "sharedbox-wifi@wlp2s0.service"], ran)
            n = len(ran)
            self.check()                                       # only once
            self.assertEqual(len(ran), n)


    # lost records, failed unblocks, Tailscale, and the live cable check

    def test_lease_lost_while_blocked_and_cable_dead(self):
        g.standby("x")
        g.resume("x", "guard", quiet=True)
        ended = g.read_json(g.ENDED)
        ended["ts"] -= g.RECHECK_AFTER_END_S + 60     # long after
        g.write_json(g.ENDED, ended)
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "1\n")   # blocked, no lease (record lost)
        self.check()                                       # cable works: someone's choice, left off
        self.assertEqual(self.soft("rfkill1"), "1")
        with mock.patch.object(g, "log"):
            calls = self.check(wired=(False, "eno1: no cable"))
        self.assertEqual(calls, [1])
        self.assertEqual(self.soft("rfkill1"), "0")        # reachability first

    def test_clock_back_doesnt_extend_the_window(self):
        g.write_json(g.ENDED, {"ts": 10**10, "why": "x", "by": "guard"})    # "in the future"
        write(os.path.join(self.p["SYS_RFKILL"], "rfkill1", "soft"), "1\n")
        self.assertEqual(self.check(), [1])                # not treated as "just ended": the cable is checked

    def test_resume_that_fails_keeps_the_lease(self):
        g.standby("x")
        with mock.patch.object(g, "set_soft", return_value=False), mock.patch.object(g, "log") as lg:
            done = g.resume("the cable stopped working", "guard")
        self.assertEqual(done, [])
        self.assertEqual(self.soft("rfkill1"), "1")
        self.assertIsNotNone(g.read_lease())               # kept: the next check tries again
        self.assertFalse(os.path.exists(self.p["ENDED"]))
        self.assertIn("couldn't unblock", lg.call_args[0][0])
        with mock.patch.object(g, "log"):
            self.check(wired=(False, "eno1: no cable"))   # next check
        self.assertEqual(self.soft("rfkill1"), "0")
        self.assertIsNone(g.read_lease())

    def test_resume_without_anything_to_do_is_a_noop(self):
        self.assertEqual(g.resume("x", "net-guard"), [])
        self.assertFalse(os.path.exists(self.p["ENDED"]))

    def test_check_lifts_when_tailscale_is_offline(self):
        g.standby("x")
        with mock.patch.object(g, "log"):
            calls = self.check(ts=(False, "Tailscale is offline"))
        self.assertEqual(calls, [1, 2])
        self.assertEqual(self.soft("rfkill1"), "0")
        self.assertEqual(g.read_json(g.ENDED)["why"], "Tailscale is offline")

    def test_write_json_is_atomic(self):
        g.write_json(g.LEASE, {"a": 1})
        self.assertEqual(g.read_lease(), {"a": 1})
        self.assertFalse(os.path.exists(g.LEASE + ".tmp"))

    def test_wired_links_which_ports_count(self):
        net = self.p["SYS_NET"]
        for n, kind in (("eno1", "dev"), ("enx00e04c680001", "dev"), ("docker0", ""), ("veth12ab", ""), ("br0", ""),
                        ("enp3s0", "dev"), ("wlx00c0ca000002", "wifi")):
            os.makedirs(os.path.join(net, n), exist_ok=True)
            write(os.path.join(net, n, "carrier"), "1\n" if n != "enp3s0" else "0\n")
            if kind:
                os.makedirs(os.path.join(net, n, "device"), exist_ok=True)
            if kind == "wifi":
                os.makedirs(os.path.join(net, n, "wireless"), exist_ok=True)
        addr = json.dumps([{"ifname": n, "addr_info": [{"scope": "global", "local": "10.0.0.%d" % i}]}
                           for i, n in enumerate(["eno1", "enx00e04c680001", "docker0", "br0", "wlx00c0ca000002"])])
        route = json.dumps([{"dev": "eno1", "gateway": "10.0.0.1"}, {"dev": "br0", "gateway": "10.0.0.1"},
                            {"dev": "wlx00c0ca000002", "gateway": "10.0.0.1"}])

        def fake(cmd, timeout=30):
            if cmd[:3] == ["ip", "-j", "-4"] and cmd[3] == "addr":
                return 0, addr
            if cmd[:3] == ["ip", "-j", "-4"] and cmd[3] == "route":
                return 0, route
            if cmd[0] == "ping":
                return 0, ""
            return 1, ""
        with mock.patch.object(g, "run", side_effect=fake):
            links = g.wired_links()
            verdict = g.check_wired()
        names = [x["name"] for x in links]
        self.assertEqual(sorted(names), ["eno1", "enp3s0", "enx00e04c680001"])   # docker0/veth/br0/wl* out
        by = {x["name"]: x for x in links}
        self.assertEqual(by["eno1"]["routes"], [{"gateway": "10.0.0.1", "ok": True}])
        self.assertEqual(by["enx00e04c680001"]["routes"], [])           # no default route of its own
        self.assertFalse(by["enp3s0"]["carrier"])
        self.assertEqual(verdict, (True, "cable on eno1 works"))


class GatewayAnswers(unittest.TestCase):
    def run_with(self, replies):
        seq = list(replies)
        cmds = []

        def fake(cmd, timeout=30):
            cmds.append(cmd[0] if cmd[0] == "ping" else "neigh")
            return seq.pop(0)
        with mock.patch.object(g, "run", side_effect=fake):
            return g.gateway_answers("10.0.0.1", "eno1"), cmds

    def test_cases(self):
        reach = (0, json.dumps([{"state": ["REACHABLE"]}]))
        stale = (0, json.dumps([{"state": ["STALE"]}]))
        self.assertEqual(self.run_with([(0, "")]), (True, ["ping"]))
        self.assertEqual(self.run_with([(1, ""), reach]), (True, ["ping", "neigh"]))
        # one lost burst isn't enough: the second, longer ping answers
        self.assertEqual(self.run_with([(1, ""), stale, (0, "")]), (True, ["ping", "neigh", "ping"]))
        self.assertEqual(self.run_with([(1, ""), stale, (1, ""), (1, "garbage")]),
                         (False, ["ping", "neigh", "ping", "neigh"]))


class TickOrder(unittest.TestCase):
    """With the network down and the Wi-Fi on standby, the tick brings the Wi-Fi back before any repair step."""

    def test_resume_before_repair(self):
        calls = []

        class FakeGuard:
            ENDED = "/nonexistent"

            def read_lease(self):
                return lease()

            def resume(self, why, by, quiet=False):
                calls.append(("resume", why))

            def renew(self):
                calls.append(("renew",))

        o = obs(wired=False, path_ok=False, ts="down", lease=lease(), links={}, routes=[], dongle={},
                dongle_state="", wifi_expected=True, wifi_ok=False, pkg_busy=False)
        st = {"boot_id": "b1", "down_since": 10_000 - 600, "steps": [],
              "wifi_standby": {"boot_id": "b1", "on": True, "fallbacks": []}}
        saved = {}
        with mock.patch.object(ng.os, "geteuid", return_value=0), \
                mock.patch.object(ng, "config", return_value=dict(CFG, wake=False)), \
                mock.patch.object(ng, "wifiguard", return_value=FakeGuard()), \
                mock.patch.object(ng, "observe", return_value=o), \
                mock.patch.object(ng, "load_state", return_value=st), \
                mock.patch.object(ng, "save_state", side_effect=lambda s: saved.update(s)), \
                mock.patch.object(ng, "journal_notice"), \
                mock.patch.object(ng.time, "time", return_value=10_000), \
                mock.patch.object(ng, "act", side_effect=lambda name, obs: calls.append(("act", name))):
            ng.cmd_tick(None)
        self.assertEqual(calls[0], ("resume", "the cable stopped working: eno1: no cable"))
        self.assertIn(("act", "reconfigure"), calls)
        self.assertFalse(saved["wifi_standby"]["on"])
        self.assertEqual(saved["history"][0]["action"], "wifi_resume")


class TickResumed(unittest.TestCase):
    def test_guard_lifted_it_and_tick_double_checks(self):
        calls = []

        class FakeGuard:
            ENDED = "/nonexistent"

            def read_lease(self):
                return None

            def resume(self, why, by, quiet=False):
                calls.append(("resume", why, by))
                return []

        o = obs(lease=None, ended={"ts": 9990, "why": "the cable stopped working", "by": "guard"}, links={},
                routes=[], dongle={}, dongle_state="", wifi_expected=False, wifi_ok=False, pkg_busy=False)
        st = {"boot_id": "b1", "wifi_standby": {"boot_id": "b1", "on": True, "fallbacks": []}}
        with mock.patch.object(ng.os, "geteuid", return_value=0), \
                mock.patch.object(ng, "config", return_value=dict(CFG, wake=False)), \
                mock.patch.object(ng, "wifiguard", return_value=FakeGuard()), \
                mock.patch.object(ng, "observe", return_value=o), \
                mock.patch.object(ng, "load_state", return_value=st), \
                mock.patch.object(ng, "save_state"), mock.patch.object(ng, "journal_notice"), \
                mock.patch.object(ng.time, "time", return_value=10_000):
            ng.cmd_tick(None)
        self.assertEqual(calls, [("resume", "the cable stopped working", "net-guard")])


class TuneWording(unittest.TestCase):
    def status(self, **kw):
        s = {"timer": True, "on": True, "wifi": "treehouse", "pinned": [], "state": {}, "standby": "auto",
             "radios": [dict(RADIO)], "lease": None, "standby_ended": None,
             "links": {"eno1": {"kind": "wired", "carrier": True, "ipv4": ["10.0.0.5"], "metric": 100}}}
        s.update(kw)
        s["standby_label"] = ng.standby_label(s)
        return s

    def test_labels(self):
        self.assertEqual(ng.standby_label(self.status(lease=lease())), "Wi-Fi on standby (cable works)")
        self.assertEqual(ng.standby_label(self.status()), "Wi-Fi in use")
        self.assertEqual(ng.standby_label(self.status(standby="off")), "Wi-Fi in use (standby turned off)")
        self.assertIsNone(ng.standby_label(self.status(radios=[])))
        self.assertIn("not by treehouse", ng.standby_label(self.status(radios=[dict(RADIO, soft=True)])))
        with mock.patch.object(ng.time, "time", return_value=10_030):
            s = self.status(state={"wifi_standby": {"ok_since": 10_000, "wait_s": 120}})
        self.assertIn("on standby in", s["standby_label"])

    def test_box_tune_shows_it(self):
        s = self.status(lease=lease(), standby_ended={"ts": 999_000, "why": "the cable stopped working", "by": "guard"})
        r = {x["name"]: x for x in tune.check_netguard(s, now=1_000_000)}
        f = r["Wi-Fi standby while the cable works"]
        self.assertEqual(f["now"], "Wi-Fi on standby (cable works)")
        self.assertIn("the cable stopped working", f["why"])
        self.assertIn("Wi-Fi on standby (cable works)", "\n".join(tune.network_lines(s)))
        self.assertIn("Wi-Fi in use", "\n".join(tune.network_lines(self.status())))


class Shipped(unittest.TestCase):
    def read(self, *p):
        with open(os.path.join(ROOT, *p)) as f:
            return f.read()

    def test_guard_units(self):
        t = self.read("systemd", "sharedbox-wifi-guard.timer")
        self.assertIn("OnUnitActiveSec=15s", t)
        self.assertIn("OnBootSec=5s", t)
        svc = self.read("systemd", "sharedbox-wifi-guard.service")
        self.assertIn("/usr/lib/sharedbox/sharedbox-wifi-guard check", svc)
        self.assertIn("SyslogIdentifier=sharedbox-netguard", svc)

    def test_guard_unit_has_a_shell_fallback(self):
        svc = self.read("systemd", "sharedbox-wifi-guard.service")
        line = next(ln for ln in svc.splitlines() if ln.startswith("ExecStopPost="))
        self.assertIn('"$$SERVICE_RESULT" = success', line)           # $$: the shell expands it, not systemd
        self.assertIn("/sys/class/rfkill/rfkill*", line)
        self.assertIn('= wlan ] && echo 0 > $$d/soft', line)
        self.assertNotIn(" $d", line)
        self.assertIn("TimeoutStartSec=5min", svc)

    def test_guard_is_standalone(self):
        src = self.read("lib", "sharedbox-wifi-guard")
        imports = [ln for ln in src.splitlines() if ln.startswith(("import ", "from "))]
        stdlib = {"argparse", "fcntl", "glob", "json", "os", "signal", "subprocess", "sys", "time"}
        self.assertEqual({ln.split()[1].split(".")[0] for ln in imports} - stdlib, set())   # no treehouse module

    def test_install_uninstall(self):
        inst = self.read("install.sh")
        self.assertIn("sharedbox-wifi-guard; do", inst)
        self.assertIn("enable --now sharedbox-wifi-guard.timer", inst)
        un = self.read("uninstall.sh")
        # timers off, then wait for a running tick/check (stop), then lift the standby; the lease file isn't
        # deleted behind resume's back (it only goes once no radio is blocked)
        i_off = un.index("sharedbox-wifi-guard.timer")
        i_stop = un.index("systemctl stop sharedbox-netguard.service sharedbox-wifi-guard.service")
        i_res = un.index("sharedbox-wifi-guard resume")
        self.assertLess(i_off, i_stop)
        self.assertLess(i_stop, i_res)
        self.assertNotIn("rm -f /var/lib/sharedbox/wifi-standby.json", un)
        # a radio still blocked after resume: one direct retry, then stop with the checker running again
        i_check = un.index("if wifi_blocked; then\n    echo \"WARNING")
        self.assertLess(i_res, i_check)
        self.assertLess(i_check, un.index("rm -f /etc/systemd/system/sharedbox-*.{service,timer,path}"))
        self.assertLess(i_check, un.index("rm -rf /usr/lib/sharedbox"))
        self.assertIn("systemctl enable --now sharedbox-wifi-guard.timer", un)
        # the guard's timer starts before net-guard's
        self.assertLess(inst.index("enable --now sharedbox-wifi-guard.timer"),
                        inst.index("enable --now sharedbox-netguard.timer"))

    def test_telemetry_and_help(self):
        import sbtelemetry as T
        self.assertIn("wifi_standby", T.NETGUARD_ACTIONS)
        self.assertIn("wifi_resume", T.NETGUARD_ACTIONS)
        help_ = self.read("share", "HELP.md")
        self.assertIn("WIFI_STANDBY=off", help_)
        self.assertIn("Wi-Fi on standby (cable works)", help_)


if __name__ == "__main__":
    unittest.main()
