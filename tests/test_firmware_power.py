"""BIOS settings for a server (sharedbox-tune check_firmware/apply_firmware, against a fake
/sys/class/firmware-attributes tree) and turning machines on and off (lib/sbpower.py, the signed requests between
machines, net-guard leaving a machine off on purpose, sharedbox-admin's power_action). Stdlib only, no root:
    python3 -m unittest discover -s tests -v"""

import importlib.machinery
import importlib.util
import ipaddress
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbfed  # noqa: E402
import sbpower  # noqa: E402


def put(path, text):
    with open(path, "w") as f:
        f.write(text)


def get(path):
    with open(path) as f:
        return f.read()


def load(name, rel):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, "lib", rel))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(mod)
    return mod


tune = load("sbtune_fw", "sharedbox-tune")
ng = load("sbnetguard_pw", "sharedbox-netguard")
adm = load("sbadmin_pw", "sharedbox-admin")

# a few attributes as an HP business desktop's hp-bioscfg shows them (names and values as the firmware gives them)
HP_ATTRS = {
    "After Power Loss": ("Power Off", "Power Off;Power On;Previous State"),
    "Wake On LAN": ("Disabled", "Disabled;Boot to Network;Boot to Hard Drive;Boot to Normal Boot Order"),
    "S5 Maximum Power Savings": ("Disable", "Disable;Enable"),
    "Virtualization Technology (VTx)": ("Disable", "Disable;Enable"),
    "Virtualization Technology for Directed I!O (VTd)": ("Disable", "Disable;Enable"),
    "Prompt on Fixed Storage Change": ("Enable", "Disable;Enable"),
    "Configure Legacy Support and Secure Boot": (
        "Legacy Support Enable and Secure Boot Disable",
        "Legacy Support Enable and Secure Boot Disable;Legacy Support Disable and Secure Boot Enable;"
        "Legacy Support Disable and Secure Boot Disable"),
    "Audio Device": ("Enable", "Disable;Enable"),
    "Media Card Reader!SD_RDR USB": ("Enable", "Disable;Enable"),
    "Embedded LAN controller": ("Enable", "Disable;Enable"),
    "M.2 SSD": ("Enable", "Disable;Enable"),
    "Rear USB Ports": ("Enable", "Disable;Enable"),
}


class Firmware(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "fw")
        self.drv = os.path.join(self.root, "hp-bioscfg")
        for name, (cur, possible) in HP_ATTRS.items():
            d = os.path.join(self.drv, "attributes", name)
            os.makedirs(d)
            put(os.path.join(d, "current_value"), cur + "\n")
            if possible is not None:
                put(os.path.join(d, "possible_values"), possible + "\n")
                put(os.path.join(d, "type"), "enumeration\n")
        put(os.path.join(self.drv, "attributes", "pending_reboot"), "0\n")
        for a, role in (("Setup Password", "bios-admin"), ("Power-On Password", "power-on")):
            d = os.path.join(self.drv, "authentication", a)
            os.makedirs(d)
            put(os.path.join(d, "is_enabled"), "0\n")
            put(os.path.join(d, "role"), role + "\n")
        self.efi = os.path.join(self.tmp, "efi")
        os.makedirs(self.efi)
        self.setting = {}
        self.orig = (tune.FIRMWARE_ROOT, tune.FIRMWARE_STATE, tune.EFI_DIR, tune.tune_setting, tune.CHASSIS_TYPE)
        tune.CHASSIS_TYPE = os.path.join(self.tmp, "chassis_type")
        put(tune.CHASSIS_TYPE, "3\n")  # SMBIOS 3: a desktop
        tune.FIRMWARE_ROOT = self.root
        tune.FIRMWARE_STATE = os.path.join(self.tmp, "state", "firmware-tune.json")
        tune.EFI_DIR = self.efi
        tune.tune_setting = lambda k, d="auto": self.setting.get(k, d)

    def tearDown(self):
        tune.FIRMWARE_ROOT, tune.FIRMWARE_STATE, tune.EFI_DIR, tune.tune_setting, tune.CHASSIS_TYPE = self.orig
        shutil.rmtree(self.tmp, True)

    def cur(self, name):
        return get(os.path.join(self.drv, "attributes", name, "current_value")).strip()

    def test_table_never_names_network_usb_or_disks(self):
        for drv, rows in tune.FIRMWARE_TABLE.items():
            for intent, label, names, wants, why in rows:
                self.assertTrue(label and why and wants, (drv, intent))
                for n in names:
                    if intent in ("wake-on-lan", "card-reader"):
                        continue  # "LAN" in a Wake-on-LAN setting, "USB" in how HP names its card reader
                    self.assertNotRegex(n, r"(?i)lan|nic|ethernet|network|usb|m\.2|sata|nvme|storage controller|pxe",
                                        (drv, n))
            self.assertEqual(len({r[0] for r in rows}), len(rows), f"{drv}: an intent twice")

    def test_plan_and_check_against_hp_names(self):
        plan = {p["attr"]: p for p in tune.firmware_plan(self.drv, "hp-bioscfg")}
        self.assertEqual(plan["After Power Loss"]["want"], "Previous State")  # a held-off machine stays off
        self.assertEqual(plan["Wake On LAN"]["want"], "Boot to Normal Boot Order")
        self.assertEqual(plan["Configure Legacy Support and Secure Boot"]["want"],
                         "Legacy Support Disable and Secure Boot Disable")
        self.assertEqual(plan["Media Card Reader!SD_RDR USB"]["want"], "Disable")
        for never in ("Embedded LAN controller", "M.2 SSD", "Rear USB Ports",
                      "Virtualization Technology for Directed I!O (VTd)"):
            self.assertNotIn(never, plan)
        self.assertNotIn("Internal Speakers", plan)  # this model doesn't have it: skipped, no finding
        res = tune.check_firmware()
        self.assertTrue(all(r["kind"] == "treehouse" for r in res))
        bad = {r["name"] for r in res if not r["ok"]}
        self.assertIn("BIOS: can be turned on over the network (Wake-on-LAN)", bad)
        self.assertNotIn("BIOS: keeps the network card listening while off", bad)

    def test_apply_writes_then_check_is_clean(self):
        msg = tune.apply_firmware()
        self.assertIn("next restart", msg)
        self.assertEqual(self.cur("After Power Loss"), "Previous State")
        self.assertEqual(self.cur("Prompt on Fixed Storage Change"), "Disable")
        self.assertEqual(self.cur("Embedded LAN controller"), "Enable")
        self.assertEqual(self.cur("Rear USB Ports"), "Enable")
        put(os.path.join(self.drv, "attributes", "pending_reboot"), "1\n")
        res = tune.check_firmware()
        self.assertTrue(all(r["ok"] for r in res), res)
        self.assertTrue(any("next restart" in r["now"] for r in res))
        self.assertIn("as a server wants them", tune.apply_firmware())

    def test_legacy_left_alone_without_uefi_and_secure_boot_kept(self):
        os.rmdir(self.efi)
        self.assertNotIn("Configure Legacy Support and Secure Boot",
                         [p["attr"] for p in tune.firmware_plan(self.drv, "hp-bioscfg")])
        os.makedirs(self.efi)
        p = os.path.join(self.drv, "attributes", "Configure Legacy Support and Secure Boot", "current_value")
        put(p, "Legacy Support Disable and Secure Boot Enable\n")
        plan = {x["attr"]: x for x in tune.firmware_plan(self.drv, "hp-bioscfg")}
        self.assertEqual(plan["Configure Legacy Support and Secure Boot"]["want"],
                         "Legacy Support Disable and Secure Boot Enable")

    def test_bios_password_only_reports(self):
        put(os.path.join(self.drv, "authentication", "Setup Password", "is_enabled"), "1\n")
        self.assertIn("password", tune.apply_firmware())
        self.assertEqual(self.cur("After Power Loss"), "Power Off")
        res = [r for r in tune.check_firmware() if not r["ok"]]
        self.assertTrue(res and all(r["kind"] == "owner" and "password" in r["now"] for r in res))

    def test_report_and_off_modes(self):
        self.setting["FIRMWARE_TUNE"] = "report"
        self.assertIn("only reported", tune.apply_firmware())
        self.assertEqual(self.cur("After Power Loss"), "Power Off")
        self.assertTrue(all(r["kind"] == "owner" for r in tune.check_firmware() if not r["ok"]))
        self.setting["FIRMWARE_TUNE"] = "off"
        self.assertEqual(tune.check_firmware(), [])
        self.assertIn("left alone", tune.apply_firmware())

    def test_refused_write_is_noted_and_not_retried(self):
        if os.geteuid() == 0:
            self.skipTest("root can write a read-only file")
        p = os.path.join(self.drv, "attributes", "Audio Device", "current_value")
        os.chmod(p, 0o444)
        msg = tune.apply_firmware()
        self.assertIn("refused Audio Device", msg)
        self.assertEqual(self.cur("After Power Loss"), "Previous State")  # the rest went through
        st = json.loads(get(tune.FIRMWARE_STATE))
        self.assertIn("hp-bioscfg/Audio Device", st["refused"])
        self.assertNotIn("refused", tune.apply_firmware())  # not tried again at the next boot
        r = next(r for r in tune.check_firmware() if r["name"] == "BIOS: sound card off")
        self.assertEqual(r["kind"], "owner")
        self.assertIn("refused", r["now"])
        self.assertFalse(tune.firmware_refused(st, "hp-bioscfg", "Audio Device", "Disable",
                                               now=st["refused"]["hp-bioscfg/Audio Device"]["at"] + 31 * 86400))

    def test_no_driver_is_silent(self):
        shutil.rmtree(self.drv)
        self.assertEqual(tune.check_firmware(), [])
        self.assertIn("can't be changed from Linux", tune.apply_firmware())

    def test_dell_values_with_trailing_semicolon(self):
        shutil.rmtree(self.drv)
        d = os.path.join(self.root, "dell-wmi-sysman")
        for name, cur, possible in (("AcPwrRcvry", "Off", "Off;On;Last;"),
                                    ("WakeOnLan", "Disabled", "Disabled;LanOnly;WlanOnly;LanWlan;LanWithPxeBoot;"),
                                    ("DeepSleepCtrl", "S4AndS5", "Disabled;S5Only;S4AndS5;")):
            os.makedirs(os.path.join(d, "attributes", name))
            put(os.path.join(d, "attributes", name, "current_value"), cur)
            put(os.path.join(d, "attributes", name, "possible_values"), possible)
        self.assertEqual(tune.firmware_driver(self.root)[0], "dell-wmi-sysman")
        plan = {p["attr"]: p["want"] for p in tune.firmware_plan(d, "dell-wmi-sysman")}
        self.assertEqual(plan, {"AcPwrRcvry": "Last", "WakeOnLan": "LanOnly", "DeepSleepCtrl": "Disabled"})

    def test_lenovo_wake_value_by_generation(self):
        shutil.rmtree(self.drv)
        d = os.path.join(self.root, "thinklmi")  # the directory name the kernel's think-lmi driver makes
        for name, cur, possible in (("WakeonLAN", "Disabled", "Disabled;Boot Order;Network Group;SATA 1"),
                                    ("AfterPowerLoss", "Power Off", "Power On;Power Off;Last State")):
            os.makedirs(os.path.join(d, "attributes", name))
            put(os.path.join(d, "attributes", name, "current_value"), cur)
            put(os.path.join(d, "attributes", name, "possible_values"), possible)
        self.assertEqual(tune.firmware_driver(self.root)[0], "thinklmi")
        self.assertEqual({p["attr"]: p["want"] for p in tune.firmware_plan(d, "thinklmi")},
                         {"WakeonLAN": "Boot Order", "AfterPowerLoss": "Last State"})

    def test_power_loss_falls_back_to_power_on(self):
        put(os.path.join(self.drv, "attributes", "After Power Loss", "possible_values"), "Power Off;Power On\n")
        plan = {p["attr"]: p["want"] for p in tune.firmware_plan(self.drv, "hp-bioscfg")}
        self.assertEqual(plan["After Power Loss"], "Power On")

    def test_secure_boot_never_changes(self):
        """Legacy off keeps the Secure Boot half exactly as it is, both ways (a changed Secure Boot state makes HP
        stop at a confirmation prompt at the next start, and could stop an unsigned kernel from booting)."""
        p = os.path.join(self.drv, "attributes", "Configure Legacy Support and Secure Boot", "current_value")
        for now, want in (("Legacy Support Enable and Secure Boot Disable",
                           "Legacy Support Disable and Secure Boot Disable"),
                          ("Legacy Support Disable and Secure Boot Enable",
                           "Legacy Support Disable and Secure Boot Enable"),
                          ("Legacy Support Disable and Secure Boot Disable",
                           "Legacy Support Disable and Secure Boot Disable")):
            put(p, now + "\n")
            tune.apply_firmware()
            self.assertEqual(self.cur("Configure Legacy Support and Secure Boot"), want, now)
            self.assertEqual("Secure Boot Enable" in self.cur("Configure Legacy Support and Secure Boot"),
                             "Secure Boot Enable" in now)
        # a model whose list lacks the same-Secure-Boot choice: left alone, never the other Secure Boot state
        put(os.path.join(self.drv, "attributes", "Configure Legacy Support and Secure Boot", "possible_values"),
            "Legacy Support Enable and Secure Boot Disable;Legacy Support Disable and Secure Boot Enable\n")
        put(p, "Legacy Support Enable and Secure Boot Disable\n")
        self.assertNotIn("Configure Legacy Support and Secure Boot",
                         [x["attr"] for x in tune.firmware_plan(self.drv, "hp-bioscfg")])

    def test_laptop_only_reports(self):
        for t in ("9", "10", "31"):
            put(tune.CHASSIS_TYPE, t + "\n")
            self.assertIn("laptop", tune.apply_firmware())
            self.assertEqual(self.cur("Audio Device"), "Enable")
            self.assertEqual(self.cur("After Power Loss"), "Power Off")
            res = [r for r in tune.check_firmware() if not r["ok"]]
            self.assertTrue(res and all(r["kind"] == "owner" and "laptop" in r["now"] for r in res))


def report(nets=(("eno1", "10.0.0.0/24"),), wired=(("eno1", "aa:bb:cc:00:00:01", True),)):
    return {"wired": [{"iface": i, "mac": m, "carrier": c} for i, m, c in wired],
            "lan": [{"iface": i, "net": n, "brd": str(ipaddress.ip_network(n).broadcast_address)} for i, n in nets]}


class Power(unittest.TestCase):
    def test_self_report_reads_sysfs_and_ip(self):
        tmp = tempfile.mkdtemp()
        try:
            for n, mac, carrier, wifi in (("eno1", "AA:BB:CC:00:00:01", "1", False), ("wlx1", "aa:bb:cc:00:00:09",
                                                                                       "1", True),
                                          ("tailscale0", "", "1", False)):
                os.makedirs(os.path.join(tmp, n))
                if n != "tailscale0":
                    os.makedirs(os.path.join(tmp, n, "device"))
                if wifi:
                    os.makedirs(os.path.join(tmp, n, "wireless"))
                put(os.path.join(tmp, n, "address"), mac)
                put(os.path.join(tmp, n, "carrier"), carrier)
            ip = json.dumps([{"ifname": "lo", "addr_info": [{"local": "127.0.0.1", "prefixlen": 8}]},
                             {"ifname": "eno1", "addr_info": [{"local": "10.0.0.29", "prefixlen": 24}]},
                             {"ifname": "tailscale0", "addr_info": [{"local": "100.64.0.1", "prefixlen": 32}]},
                             {"ifname": "docker0", "addr_info": [{"local": "172.17.0.1", "prefixlen": 16}]}])
            rep = sbpower.self_report(tmp, ip)
        finally:
            shutil.rmtree(tmp, True)
        self.assertEqual(rep["wired"], [{"iface": "eno1", "mac": "aa:bb:cc:00:00:01", "carrier": True}])
        self.assertEqual(rep["lan"], [{"iface": "eno1", "net": "10.0.0.0/24", "brd": "10.0.0.255"}])

    def test_clean_report_drops_junk(self):
        rep = sbpower.clean_report({"wired": [{"mac": "zz"}, {"iface": "eno1", "mac": "AA:BB:CC:00:00:01"}],
                                    "lan": [{"net": "10.0.0.0/24", "brd": "10.0.0.7"},
                                            {"iface": "eno1", "net": "10.0.0.0/24", "brd": "10.0.0.255"}]})
        self.assertEqual(rep["wired"], [{"iface": "eno1", "mac": "aa:bb:cc:00:00:01", "carrier": False}])
        self.assertEqual(len(rep["lan"]), 1)
        self.assertIsNone(sbpower.clean_report("x"))

    def test_holds_end_when_the_machine_comes_back(self):
        machines = sbpower.merge_machines("birchbox", report(), "primary", 1000,
                                          {"oakbox": {"power": report(), "role": "secondary", "ts": 900}})
        self.assertEqual(machines["birchbox"]["ts"], 1000)
        self.assertEqual(machines["oakbox"]["role"], "secondary")
        holds = {"oakbox": {"at": 950, "by": "ada"}}
        self.assertTrue(sbpower.hold_active(holds, machines, "oakbox", 1000))
        machines["oakbox"]["ts"] = 2000      # it published a roster after the hold: it's back on
        self.assertFalse(sbpower.hold_active(holds, machines, "oakbox", 2001))
        self.assertFalse(sbpower.hold_active({"oakbox": {"at": 950}}, {}, "oakbox", 950 + 91 * 86400))
        merged = sbpower.merge_holds({"oakbox": {"at": 900, "by": "a"}}, [{"oakbox": {"at": 2100, "by": "b"}}, None],
                                     machines, 2200)
        self.assertEqual(merged, {"oakbox": {"at": 2100, "by": "b"}})
        self.assertEqual(sbpower.merge_holds({"oakbox": {"at": 900}}, [], machines, 2200), {})
        # turned on again by hand on one machine: that travels too, and beats the older hold everywhere
        machines["oakbox"]["ts"] = 100
        merged = sbpower.merge_holds({"oakbox": {"at": 900, "by": "a", "cleared": 950}}, [{"oakbox": {"at": 900}}],
                                     machines, 1000)
        self.assertEqual(merged, {"oakbox": {"at": 900, "by": "a", "cleared": 950}})
        self.assertFalse(sbpower.hold_active(merged, machines, "oakbox", 1000))
        self.assertTrue(sbpower.hold_active({"oakbox": {"at": 990, "cleared": 950}}, machines, "oakbox", 1000))

    def test_hold_survives_a_roster_sent_while_going_off_and_clock_skew(self):
        machines = {"oakbox": {"ts": 1030}}   # a roster it sent in the 15 s before it went off, or a clock ahead
        holds = {"oakbox": {"at": 1000, "by": "ada"}}
        self.assertTrue(sbpower.hold_active(holds, machines, "oakbox", 1100))
        machines["oakbox"]["ts"] = 1000 + sbpower.SKEW + 1
        self.assertFalse(sbpower.hold_active(holds, machines, "oakbox", 1200))
        # its own last roster still carried the hold: it was told and went off with it, so the hold stays
        merged = sbpower.merge_holds(holds, [], machines, 1200, own={"oakbox": {"oakbox": {"at": 1000}}})
        self.assertTrue(merged["oakbox"]["self"])
        self.assertTrue(sbpower.hold_active(merged, machines, "oakbox", 1200))
        # its own roster says it's on again (cleared), or doesn't carry the hold: over
        for own in ({"oakbox": {"oakbox": {"at": 1000, "cleared": 1300}}}, {"oakbox": {}}, {}):
            merged = sbpower.merge_holds(holds, [], machines, 1200, own=own)
            self.assertFalse(sbpower.hold_active(merged, machines, "oakbox", 1200), own)

    def test_peer_hold_times_are_capped(self):
        merged = sbpower.merge_holds({}, [{"oakbox": {"at": 10 ** 12, "cleared": 10 ** 12}}], {}, 1000)
        self.assertEqual(merged["oakbox"]["at"], 1000 + sbpower.SKEW)
        self.assertEqual(merged["oakbox"]["cleared"], 1000 + sbpower.SKEW)
        # a later real event still wins over a far-future one
        later = sbpower.merge_holds(merged, [{"oakbox": {"at": 1000 + 2 * sbpower.SKEW}}], {}, 1000 + 2 * sbpower.SKEW)
        self.assertTrue(sbpower.hold_active(later, {}, "oakbox", 1000 + 2 * sbpower.SKEW))

    def test_own_hold_ends_after_a_restart(self):
        holds = {"oakbox": {"at": 1000, "by": "ada"}, "elmbox": {"at": 1000}}
        self.assertIsNone(sbpower.end_own_hold(holds, "oakbox", booted=900, now=1010))   # still going off
        out = sbpower.end_own_hold(holds, "oakbox", booted=5000, now=5100)              # back on
        self.assertEqual(out["oakbox"], {"at": 1000, "by": "ada", "cleared": 5100})
        self.assertEqual(out["elmbox"], holds["elmbox"])
        self.assertIsNone(sbpower.end_own_hold(out, "oakbox", booted=5000, now=5200))
        self.assertIsNone(sbpower.end_own_hold({}, "oakbox", booted=5000, now=5200))

    def test_who_can_wake_whom(self):
        m = {"birchbox": report(), "oakbox": report(wired=(("eno1", "aa:bb:cc:00:00:02", True),)),
             "elmbox": report(nets=(("eno1", "192.168.5.0/24"),))}
        self.assertEqual(sbpower.senders("oakbox", m, {"birchbox", "elmbox"}, "elmbox"), ["birchbox"])
        self.assertEqual(sbpower.senders("oakbox", m, {"birchbox"}, "birchbox"), ["birchbox"])
        self.assertEqual(sbpower.lan_brd(m["birchbox"], m["oakbox"]), "10.0.0.255")
        self.assertEqual(sbpower.wake_target(m["oakbox"]), (["aa:bb:cc:00:00:02"], ""))
        wifi = report(wired=(("enp2s0", "aa:bb:cc:00:00:03", False),))
        macs, why = sbpower.wake_target(wifi)
        self.assertEqual(macs, ["aa:bb:cc:00:00:03"])
        self.assertIn("Wi-Fi", why)
        self.assertEqual(sbpower.wake_target({"wired": [], "lan": []})[0], [])

    def test_off_warnings(self):
        m = {"birchbox": dict(report(), role="primary"), "oakbox": dict(report(), role="secondary"),
             "elmbox": dict(report(nets=(("eno1", "192.168.5.0/24"),)), role="secondary")}
        w = " ".join(sbpower.off_warnings("birchbox", m, {"birchbox", "oakbox", "elmbox"}, "oakbox"))
        self.assertIn("main machine", w)
        self.assertNotIn("last machine", w)
        w = " ".join(sbpower.off_warnings("oakbox", m, {"oakbox"}, "oakbox"))
        self.assertIn("last machine", w)
        self.assertIn("you're using now", w)
        w = " ".join(sbpower.off_warnings("oakbox", m, {"oakbox", "elmbox"}, "elmbox"))
        self.assertIn("no machine that's on shares a network with birchbox, oakbox", w)
        m["oakbox"] = dict(report(wired=()), role="secondary")
        w = " ".join(sbpower.off_warnings("oakbox", m, {"oakbox", "birchbox"}, "birchbox"))
        self.assertIn("can't be turned on over the network", w)
        # elmbox was already out of reach before: turning oakbox off changes nothing for it
        self.assertEqual(sbpower.off_warnings("oakbox", dict(m, oakbox=report()), {"oakbox", "birchbox"}, "birchbox"),
                         [])

    def test_magic_packet_and_send(self):
        pkt = sbpower.magic_packet("AA:BB:CC:DD:EE:FF")
        self.assertEqual(len(pkt), 102)
        self.assertEqual(pkt[6:12], bytes.fromhex("aabbccddeeff"))
        with self.assertRaises(ValueError):
            sbpower.magic_packet("aa:bb")
        sent = []

        class Sock:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def setsockopt(self, *a):
                pass

            def sendto(self, data, dst):
                sent.append((len(data), dst))
        self.assertEqual(sbpower.send_magic(["aa:bb:cc:dd:ee:ff"], "10.0.0.255", Sock), 4)
        self.assertEqual({d for _, d in sent}, {("10.0.0.255", 9), ("10.0.0.255", 7), ("255.255.255.255", 9),
                                               ("255.255.255.255", 7)})

    def test_request_checks(self):
        boxes = {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2"}
        doc = sbpower.make_request("off", "birchbox", "oakbox", by="ada", now=1000)
        ok = lambda d, **k: sbpower.check_request(d, k.get("me", "oakbox"), boxes, k.get("now", 1000),  # noqa: E731
                                                  k.get("seen", {}), k.get("ip", "100.64.0.1"))
        self.assertEqual(ok(doc), (True, ""))
        self.assertFalse(ok(doc, seen={doc["nonce"]: 999})[0])            # replay
        self.assertFalse(ok(doc, now=1000 + sbpower.SKEW + 1)[0])         # too old
        self.assertFalse(ok(doc, me="birchbox")[0])                       # meant for another machine
        self.assertFalse(ok(doc, ip="100.64.0.9")[0])                     # sent from someone else's address
        self.assertFalse(ok(doc, ip="")[0])                               # no address given: refused
        self.assertFalse(ok(dict(doc, op="reboot"))[0])
        self.assertFalse(ok(dict(doc, kind="roster"))[0])
        self.assertFalse(ok(dict(doc, **{"from": "oakbox"}))[0])          # from itself
        self.assertFalse(ok(dict(doc, **{"from": "elmbox"}))[0])          # not one of ours
        self.assertEqual(sbpower.prune_nonces({"a": 0, "b": 990}, 1000), {"b": 990})

    def test_running_summary(self):
        out = sbpower.running_summary([{"user": "ada", "mem": 5, "items": [{"kind": "server", "name": "api"}] * 15},
                                       {"user": "bob", "mem": 9, "items": []},
                                       {"user": "cy", "mem": 9, "items": [{"kind": "agent", "name": "claude"}]}])
        self.assertEqual([a["user"] for a in out], ["cy", "ada"])
        self.assertEqual((len(out[1]["items"]), out[1]["more"]), (12, 3))

    def test_busy_only_for_real_package_runs(self):
        proc = tempfile.mkdtemp()

        def proc_entry(pid, comm, *argv):
            os.makedirs(os.path.join(proc, pid))
            put(os.path.join(proc, pid, "comm"), comm + "\n")
            with open(os.path.join(proc, pid, "cmdline"), "wb") as f:
                f.write(b"\0".join(a.encode() for a in argv) + b"\0")
        # always running on Ubuntu, only waits for shutdown; `apt list` / `apt-get check` change nothing
        proc_entry("700", "unattended-upgr", "/usr/bin/python3",
                   "/usr/share/unattended-upgrades/unattended-upgrade-shutdown", "--wait-for-signal")
        proc_entry("701", "apt", "apt", "list", "--upgradable")
        proc_entry("702", "apt-get", "apt-get", "check")
        proc_entry("703", "bash", "bash")
        self.assertEqual(sbpower.busy_reasons(proc), [])
        proc_entry("800", "unattended-upgr", "/usr/bin/python3", "/usr/bin/unattended-upgrade")
        self.assertEqual(sbpower.busy_reasons(proc), ["a package install"])
        for comm, argv in (("apt-get", ("apt-get", "-y", "install", "jq")), ("dpkg", ("dpkg", "--configure", "-a")),
                           ("apt-get", ("apt-get", "satisfy", "jq (>= 1.6)")), ("apt-get", ("apt-get", "dselect-upgrade")),
                           # anywhere on the command line: run through an interpreter with options, or via env
                           ("unattended-upgr", ("/usr/bin/python3", "-E", "-s", "/usr/bin/unattended-upgrade", "-d")),
                           ("unattended-upgr", ("unattended-upgrade",))):
            self.assertTrue(sbpower.package_run(comm, list(argv)), argv)
        for comm, argv in (("unattended-upgr", ("/usr/bin/python3", "-E",
                                                "/usr/share/unattended-upgrades/unattended-upgrade-shutdown")),
                           ("apt", ("apt", "show", "jq"))):
            self.assertFalse(sbpower.package_run(comm, list(argv)), argv)


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class Signing(unittest.TestCase):
    def test_power_requests_need_the_power_namespace(self):
        tmp = tempfile.mkdtemp()
        try:
            key = os.path.join(tmp, "k")
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
            pub = get(key + ".pub")
            signers = os.path.join(tmp, "allowed_signers")
            old_line = f'birchbox namespaces="{sbfed.NAMESPACE}" {sbfed.key_id(sbfed.clean_key(pub))}\n'
            put(signers, old_line)
            doc = sbpower.make_request("status", "birchbox", "oakbox")
            w = sbfed.wire(doc, key, sbpower.NAMESPACE)
            self.assertIsNone(sbfed.unwire(w, signers, "birchbox", sbpower.NAMESPACE)[0])  # roster-only trust
            put(signers, sbfed.upgrade_signers(old_line))
            self.assertEqual(sbfed.unwire(w, signers, "birchbox", sbpower.NAMESPACE)[0], doc)
            self.assertIsNone(sbfed.unwire(w, signers, "oakbox", sbpower.NAMESPACE)[0])     # someone else's name
            # a roster signature is not a power request, and the other way round
            self.assertIsNone(sbfed.unwire(w, signers, "birchbox")[0])
            self.assertEqual(sbfed.signer_line("birchbox", pub).split('"')[1], sbfed.SIGNER_NAMESPACES)
        finally:
            shutil.rmtree(tmp, True)

    def test_roster_carries_power_and_holds(self):
        doc = sbfed.build_roster("birchbox", "primary", {}, 1, 1000, power=report(),
                                 holds={"oakbox": {"at": 900, "by": "ada"}, "Bad Name": {"at": 1}})
        self.assertEqual(doc["power"]["wired"][0]["mac"], "aa:bb:cc:00:00:01")
        self.assertEqual(doc["holds"], {"oakbox": {"at": 900, "by": "ada"}})
        self.assertNotIn("power", sbfed.build_roster("birchbox", "primary", {}, 1, 1000))


class NetguardLeavesItOff(unittest.TestCase):
    NETS = [("eno1", ipaddress.ip_network("10.0.0.0/24"), "10.0.0.255")]

    def setUp(self):
        self.sent = []
        self.orig = ng.learn_peer
        ng.learn_peer = lambda addrs, subnets: ("10.0.0.5", "aa:bb:cc:00:00:09", "eno1", "10.0.0.255")

    def tearDown(self):
        ng.learn_peer = self.orig

    def tick(self, st, now, online, power):
        return ng.wake_pass(st, {"wake": True, "wake_after": 180.0}, now,
                            peers={"oakbox": {"online": online, "addrs": ["10.0.0.5"]}}, subnets=self.NETS,
                            send=lambda *a: self.sent.append(a), power=power)

    def test_no_sbpower_means_nobody_is_woken(self):
        with mock.patch.dict(sys.modules, {"sbpower": None}), mock.patch("sys.stderr"):
            self.assertTrue(ng.held({}, "oakbox", 0))

    def test_held_machine_is_not_woken_and_wired_mac_is_used(self):
        machines = {"oakbox": dict(report(wired=(("eno1", "aa:bb:cc:00:00:02", False),)), ts=10)}
        st = {}
        self.tick(st, 0, True, ({}, True))
        out = self.tick(st, 60, False, ({"machines": machines, "holds": {"oakbox": {"at": 50}}}, True))
        self.assertIn("on purpose", out[0][1])
        self.tick(st, 1000, False, ({"machines": machines, "holds": {"oakbox": {"at": 50}}}, True))
        self.assertEqual(self.sent, [])
        # turned on by hand, then it dropped off by itself (newer roster than the hold): woken again
        machines["oakbox"]["ts"] = 2000
        self.tick(st, 2000, False, ({"machines": machines, "holds": {"oakbox": {"at": 50}}}, False))
        self.assertEqual(self.sent, [])   # power.json not refreshed since this boot yet: wait
        self.tick(st, 2100, False, ({"machines": machines, "holds": {}}, True))
        self.assertEqual({m for m, _, _ in self.sent}, {"aa:bb:cc:00:00:02", "aa:bb:cc:00:00:09"})


class AdminPowerAction(unittest.TestCase):
    """Root's side of Turn on / Turn off: where the wake signal is sent from, what a remote off does."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.calls = []
        m = {"birchbox": dict(report(), role="primary", ts=1),
             "oakbox": dict(report(wired=(("eno1", "aa:bb:cc:00:00:02", True),)), role="secondary", ts=1),
             "elmbox": dict(report(nets=(("eno1", "192.168.5.0/24"),)), role="secondary", ts=1)}
        self.power_file = os.path.join(self.tmp, "power.json")
        sbpower.write_power(self.power_file, m, {})
        self.online = {"birchbox", "elmbox"}
        self.me = "elmbox"
        cfg = {"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2 elmbox=100.64.0.3", "BOX_ROLE": "secondary",
               "WEB_PORT": "8090"}
        self.cfg = cfg
        self.patches = [mock.patch.object(adm, "POWER_FILE", self.power_file),
                        mock.patch.object(adm, "fed_me", lambda c: self.me),
                        mock.patch.object(adm, "power_online", lambda c, me: set(self.online)),
                        mock.patch.object(adm, "power_ask", self.ask),
                        mock.patch.object(adm.sbpower, "send_magic", lambda macs, brd: self.calls.append(
                            ("magic", tuple(macs), brd))),
                        mock.patch.object(adm.sbpower, "self_report", lambda: m[self.me]),
                        mock.patch.object(adm.sb, "log_event", lambda *a, **k: None)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, True)

    def ask(self, cfg, peer, op, args=None, by="", timeout=20):
        self.calls.append((peer, op, args))
        return {"ok": True, "message": "ok"}

    def act(self, op, box=""):
        return adm.power_action(self.cfg, "ada", {"op": op, "box": box})

    def test_wake_goes_through_a_machine_on_its_network(self):
        r = self.act("wake", "oakbox")
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.calls, [("birchbox", "wake", {"macs": ["aa:bb:cc:00:00:02"], "brd": "10.0.0.255"})])
        self.calls.clear()
        self.me = "birchbox"
        r = self.act("wake", "oakbox")
        self.assertEqual(self.calls, [("magic", ("aa:bb:cc:00:00:02",), "10.0.0.255")])
        self.assertIn("from birchbox", r["message"])
        self.online = {"elmbox"}
        self.me = "elmbox"
        self.assertIn("No machine that's on", self.act("wake", "oakbox")["error"])
        self.assertIn("isn't one of your machines", self.act("wake", "nope")["error"])

    def off_here(self, ask_ok, **kw):
        self.me = "birchbox"
        self.online = {"birchbox", "elmbox"}
        runs = []
        ran = mock.Mock(returncode=0, stdout="", stderr="")
        with mock.patch.object(adm, "power_ask", lambda cfg, peer, op, args=None, by="", timeout=20:
                               (self.calls.append((peer, op)), {"ok": ask_ok})[1]), \
                mock.patch.object(adm.subprocess, "run", lambda cmd, **k: (runs.append(cmd), ran)[1]):
            return adm.power_off_here(self.cfg, "ada", **kw), runs

    def test_off_here_refused_when_no_peer_could_be_told(self):
        r, runs = self.off_here(False)
        self.assertFalse(r["ok"])
        self.assertTrue(r["unconfirmed"])
        self.assertIn("elmbox", r["error"])
        self.assertEqual(runs, [])                       # nothing scheduled
        d = sbpower.read_power(self.power_file)
        self.assertFalse(sbpower.hold_active(d["holds"], d["machines"], "birchbox"))
        r, runs = self.off_here(False, force=True)       # the owner said turn it off anyway
        self.assertTrue(r["ok"])
        self.assertIn("poweroff", runs[0])
        r, runs = self.off_here(True)
        self.assertEqual(r["told"], ["elmbox"])
        self.assertIn("elmbox knows to leave it off", r["message"])
        n = len(self.calls)
        r, runs = self.off_here(False, asker="elmbox")   # the asking machine notes the hold itself
        self.assertTrue(r["ok"])
        self.assertEqual(r["told"], ["elmbox"])
        self.assertEqual(self.calls[n:], [])             # and isn't asked to while it waits for this answer

    def test_remote_off_notes_a_hold_and_list(self):
        r = self.act("off", "birchbox")
        self.assertTrue(r["ok"])
        self.assertEqual(self.calls, [("birchbox", "off", None)])
        self.assertIn("birchbox", sbpower.read_power(self.power_file)["holds"])
        self.assertIn("already off", self.act("off", "oakbox")["error"])
        rows = {m["name"]: m for m in self.act("list")["machines"]}
        self.assertTrue(rows["birchbox"]["held"])
        self.assertTrue(rows["birchbox"]["hub"])
        self.assertEqual(rows["oakbox"]["senders"], ["birchbox"])
        self.act("wake", "birchbox")   # turned on by hand: the hold stops counting, here and (via rosters) there
        d = sbpower.read_power(self.power_file)
        self.assertIn("cleared", d["holds"]["birchbox"])
        self.assertFalse(sbpower.hold_active(d["holds"], d["machines"], "birchbox"))


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class PeerPowerEndToEnd(unittest.TestCase):
    """handle_peer_power with a real key: the signature is checked first, then the sender's address, then the
    nonce; a replayed request is refused."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.key = os.path.join(self.tmp, "k")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", self.key], check=True)
        other = os.path.join(self.tmp, "other")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", other], check=True)
        self.other = other
        signers = os.path.join(self.tmp, "allowed_signers")
        put(signers, sbfed.signer_line("birchbox", get(self.key + ".pub")) + "\n")
        self.nonces = os.path.join(self.tmp, "fed", "power-nonces.json")
        self.cfg = {"BOXES": "birchbox=100.64.0.1 oakbox=100.64.0.2", "BOX_ROLE": "secondary", "WEB_PORT": "8090"}
        self.patches = [mock.patch.object(adm, "FED_SIGNERS", signers),
                        mock.patch.object(adm, "POWER_NONCES", self.nonces),
                        mock.patch.object(adm, "fed_me", lambda c: "oakbox"),
                        mock.patch.object(adm, "power_status_here", lambda c: {"ok": True, "machine": "oakbox"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        shutil.rmtree(self.tmp, True)

    def send(self, w, ip="100.64.0.1"):
        return adm.handle_peer_power(self.cfg, "r1", {"action": "peer-power", "wire": w, "ip": ip})

    def test_signature_then_address_then_nonce(self):
        doc = sbpower.make_request("status", "birchbox", "oakbox", by="ada")
        forged = sbfed.wire(doc, self.other, sbpower.NAMESPACE)      # signed by a key birchbox doesn't have
        r = self.send(forged, ip="100.64.0.9")
        self.assertIn("signature", r["error"])                         # not "address": the signature comes first
        roster_sig = sbfed.wire(doc, self.key)                         # birchbox's key, roster namespace
        self.assertIn("signature", self.send(roster_sig)["error"])
        good = sbfed.wire(doc, self.key, sbpower.NAMESPACE)
        self.assertIn("address", self.send(good, ip="100.64.0.9")["error"])
        self.assertIn("address", self.send(good, ip="")["error"])
        self.assertFalse(os.path.exists(self.nonces) and doc["nonce"] in json.loads(get(self.nonces)))
        self.assertEqual(self.send(good), {"ok": True, "machine": "oakbox"})
        self.assertIn(doc["nonce"], json.loads(get(self.nonces)))
        self.assertIn("address", self.send(good, ip="100.64.0.9")["error"])  # address before nonce, even now
        self.assertIn("replay", self.send(good)["error"])


if __name__ == "__main__":
    unittest.main()
