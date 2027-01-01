"""Tests for lib/sbrecord.py (machine records): parsing, what friends may see, the steps to bring a machine back,
the roster carrying a record. python3 -m unittest tests.test_record -v"""

import importlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
try:
    import sbtestenv  # noqa: F401,E402
except ImportError:
    pass
import sbfed  # noqa: E402
import sbrecord as r  # noqa: E402

NOW = 1_800_000_000

LSBLK = json.dumps({"blockdevices": [
    {"name": "sda", "path": "/dev/sda", "type": "disk", "size": 500107862016, "model": "Example SSD 500",
     "serial": "SER123", "tran": "sata", "rota": False, "children": [
         {"name": "sda1", "path": "/dev/sda1", "type": "part", "size": 536870912, "fstype": "vfat",
          "uuid": "AB12-CD34", "mountpoints": ["/boot/efi"]},
         {"name": "sda2", "path": "/dev/sda2", "type": "part", "size": 499000000000, "fstype": "ext4",
          "uuid": "1111-2222", "label": "root", "mountpoints": ["/"]}]},
    {"name": "loop0", "path": "/dev/loop0", "type": "loop", "size": 1},
    {"name": "nvme0n1", "path": "/dev/nvme0n1", "type": "disk", "size": 1000204886016, "model": "Fast NVMe",
     "serial": "NV9", "tran": "nvme", "rota": False}]})


def record(**kw):
    facts = {
        "about": {"os": "Linux 1", "kernel": "7.0", "tailscale_ip": "100.64.0.2", "version": "abc"},
        "hardware": {"vendor": "Acme", "model": "Mini 3", "serial": "HWSERIAL", "board_serial": "BSER", "cpu": "x"},
        "drives": r.drives(LSBLK),
        "boot": {"firmware": "UEFI", "initrd": [{"file": "initrd.img-7.0", "waits": ["AB12-CD34", "DEAD-BEEF"],
                                                  "missing": ["DEAD-BEEF"]}]},
        "network": {"interfaces": [{"name": "eno1", "kind": "cable", "mac": "aa:bb:cc:dd:ee:ff", "state": "up",
                                    "ipv4": ["192.168.1.20/24"]}], "wake_mac": "aa:bb:cc:dd:ee:ff",
                    "wifi_ssid": "HomeNet"},
        "access": {"owner": "ada", "admins": ["ada"], "lan_ssh": "Tailscale only", "host_keys": ["256 SHA256:x"]},
        "treehouse": {"main": True, "backup": {"where": "oakbox", "last_ok": NOW - 3600},
                      "keeps_backups_for": ["oakbox"]},
        "fstab": r.fstab("UUID=1111-2222 / ext4 defaults 0 1\n# comment\n"),
        "devices": [{"name": "laptop1", "ips": ["100.64.0.9"], "online": False}],
        "accounts": {"ada": {"role": "owner", "servers": [{"name": "site", "about": "my site", "running": True}]},
                     "alice": {"role": "friend", "servers": [{"name": "api", "about": "alice api"}],
                               "laptops": [{"name": "alice-mbp", "os": "macOS", "ts": NOW - 60}]},
                     "bob": {"role": "friend", "servers": [{"name": "bot", "about": "bob bot"}]},
                     "../evil": {"servers": []}},
    }
    facts.update(kw)
    return r.build("birchbox", "primary", facts, NOW)


class Parsing(unittest.TestCase):
    def test_drives(self):
        d = r.drives(LSBLK)
        self.assertEqual([x["dev"] for x in d], ["/dev/sda", "/dev/nvme0n1"])  # no loop devices
        self.assertEqual(d[0]["kind"], "SSD")
        self.assertEqual(d[1]["kind"], "NVMe")
        self.assertEqual(d[0]["parts"][1]["uuid"], "1111-2222")
        self.assertEqual(d[0]["parts"][0]["mounts"], ["/boot/efi"])
        self.assertEqual(r.drives("not json"), [])

    def test_smart(self):
        s = r.smart("/dev/sda", "SMART overall-health self-assessment test result: PASSED\n"
                    "  9 Power_On_Hours          0x0032   095   095   000    Old_age   Always       -       21687\n"
                    "  5 Reallocated_Sector_Ct   0x0033   100   100   010    Pre-fail  Always       -       3\n")
        self.assertEqual(s, {"health": "PASSED", "hours": 21687, "reallocated": 3})
        n = r.smart("/dev/nvme0", "SMART overall-health self-assessment test result: PASSED\nPercentage Used: 4%\n"
                    "Power On Hours: 1,234\nMedia and Data Integrity Errors: 269\n")
        self.assertEqual(n, {"health": "PASSED", "wear": 4, "hours": 1234, "media_errors": 269})
        self.assertEqual(r.smart("/dev/x", ""), {})

    def test_initrd_waits(self):
        listing = ("-rwxr-xr-x 1 root root 1 Dec 20 lib/dracut/hooks/initqueue/finished/"
                   "devexists-\\x2fdev\\x2fdisk\\x2fby-uuid\\x2f5A5F-0E3C.sh\n"
                   "devexists-\\x2fdev\\x2fdisk\\x2fby-uuid\\x2fe381caf9-db2f-4dd3.sh\n"
                   "devexists-\\x2fdev\\x2fdisk\\x2fby-uuid\\x2f5A5F-0E3C.sh\n")
        self.assertEqual(r.initrd_waits(listing), ["5A5F-0E3C", "e381caf9-db2f-4dd3"])

    def test_lan_ssh(self):
        self.assertEqual(r.lan_ssh("Status: inactive"), "open")
        self.assertEqual(r.lan_ssh("Status: active\nAnywhere on tailscale0 ALLOW Anywhere\n"), "Tailscale only")
        self.assertEqual(r.lan_ssh("Status: active\n22/tcp ALLOW 192.168.1.0/24\n"), "allowed")
        self.assertEqual(r.lan_ssh(""), "")

    def test_grub_and_fstab(self):
        g = r.grub_cmdline('GRUB_DEFAULT=0\nGRUB_CMDLINE_LINUX_DEFAULT="quiet splash"\nGRUB_CMDLINE_LINUX=""\n')
        self.assertEqual(g["cmdline_linux_default"], "quiet splash")
        self.assertEqual(g["default"], "0")
        self.assertEqual(r.fstab("UUID=1 / ext4 defaults 0 1\n\n# x\n")[0]["where"], "/")

    def test_tailnet_devices(self):
        ts = {"User": {"1": {"LoginName": "ada@example.net"}},
              "Peer": {"a": {"HostName": "laptop1", "OS": "linux", "TailscaleIPs": ["100.64.0.9"], "UserID": 1,
                             "Online": False, "LastSeen": "2027-01-01T00:00:00Z"},
                       "b": {"HostName": "oakbox", "TailscaleIPs": ["100.64.0.3"]}}}
        d = r.tailnet_devices(ts, {"100.64.0.3"})
        self.assertEqual([x["name"] for x in d], ["laptop1"])  # treehouse machines aren't "devices"
        self.assertEqual(d[0]["user"], "ada@example.net")
        self.assertEqual(r.tailnet_devices(None, set()), [])

    def test_hardware(self):
        with tempfile.TemporaryDirectory() as d:
            for f, v in (("sys_vendor", "Acme"), ("product_name", "Mini 3"), ("product_serial", "To be filled by O.E.M."),
                         ("chassis_type", "35")):
                with open(os.path.join(d, f), "w") as fh:
                    fh.write(v + "\n")
            cpu = ("processor\t: 0\nmodel name\t: Example CPU\nphysical id\t: 0\ncore id\t\t: 0\n\n"
                   "processor\t: 1\nmodel name\t: Example CPU\nphysical id\t: 0\ncore id\t\t: 0\n")
            hw = r.hardware(d, cpu, "MemTotal:       1024 kB\n")
        self.assertEqual(hw["model"], "Mini 3")
        self.assertNotIn("serial", hw)  # placeholder text isn't a serial number
        self.assertEqual(hw["chassis"], "mini PC")
        self.assertEqual((hw["threads"], hw["cores"], hw["ram_bytes"]), (2, 1, 1024 * 1024))


class UsbWifi(unittest.TestCase):
    ts = 1_700_000_000
    card = ("1234:abcd", "00:11:22:33:44:55")

    def test_only_wifi_on_usb_and_no_random_addresses(self):
        with tempfile.TemporaryDirectory() as root:
            net = Path(root) / "net"
            device = Path(root) / "1-2.3"
            usb = device / "1-2.3:1.0"
            usb.mkdir(parents=True)
            (device / "idVendor").write_text("1234\n")
            (device / "idProduct").write_text("ABCD\n")
            (device / "serial").write_text("not collected")
            pci = Path(root) / "0000:04:00.0"
            pci.mkdir()
            for name, target in (("cable", usb), ("wlan0", pci), ("spare", usb)):
                path = net / name
                path.mkdir(parents=True)
                (path / "device").symlink_to(target)
                if name != "cable":
                    (path / "wireless").mkdir()
            spare = net / "spare"
            (spare / "address").write_text(self.card[1])
            (spare / "addr_assign_type").write_text("0")
            self.assertEqual(r.usb_wifi(net), {self.card})
            (spare / "addr_assign_type").write_text("3")  # assigned by software
            self.assertEqual(r.usb_wifi(net), {(self.card[0], "")})
            (spare / "phy80211").mkdir()
            (spare / "phy80211/macaddress").write_text("02:11:22:33:44:55")
            self.assertEqual(r.usb_wifi(net), {(self.card[0], "")})  # locally administered
            (spare / "phy80211/macaddress").write_text(self.card[1])
            self.assertEqual(r.usb_wifi(net), {self.card})
            (spare / "device").unlink()
            self.assertEqual(r.usb_wifi(net), set())
            self.assertIsNone(r.usb_wifi(net / "missing"))

    def test_cache_hits_unplug_replug_and_daily_inventory(self):
        adm = importlib.import_module("sbadminfed")
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.multiple(adm, RECORD_SELF=os.path.join(root, "self.json"), public_tunnel=lambda cfg: False), \
                mock.patch.object(adm.os, "geteuid", return_value=0), \
                mock.patch.multiple(adm.sb, limited_accounts=lambda cfg: {}, owner_account=lambda cfg: None), \
                mock.patch.object(r, "change_key", return_value="old-install"), \
                mock.patch.object(r, "collect", side_effect=lambda *args: record()) as inventory, \
                mock.patch.object(r, "usb_wifi") as sample, mock.patch.object(time, "time") as clock:
            def tick(elapsed, cards):
                clock.return_value = self.ts + elapsed
                sample.return_value = cards
                return adm.record_self({"ADMIN_USERS": ""}, "birchbox", "primary")

            # An existing daily record has no USB section yet. No adapter means no extra data.
            clock.return_value = self.ts
            old = dict(record(), key="old-install", ts=self.ts)
            adm.sb.write_json(adm.RECORD_SELF, old, mode=0o600)
            self.assertEqual(tick(0, set()), old)
            plugged = tick(300, {self.card})
            self.assertEqual(plugged["usb_wifi"][0]["last_seen"], self.ts + 300)
            self.assertEqual(r.digest(tick(600, {self.card})), r.digest(plugged))
            self.assertEqual(os.stat(os.path.join(root, "usb-wifi.json")).st_mode & 0o777, 0o600)
            self.assertEqual(tick(900, None), plugged)  # an unreadable sysfs is not an unplug
            removed = tick(1200, set())
            self.assertFalse(removed["usb_wifi"][0]["in_sample"])
            self.assertEqual(removed["usb_wifi"][0]["last_seen"], self.ts + 600)
            self.assertEqual(tick(1500, {self.card})["usb_wifi"][0]["last_seen"], self.ts + 1500)
            later = tick(5100, {self.card})
            self.assertEqual(later["usb_wifi"][0]["last_seen"], self.ts + 5100)
            self.assertEqual(r.public_copy(later), r.public_copy(old))
            inventory.assert_not_called()
            fresh = tick(86400, set())
            inventory.assert_called_once()
            self.assertEqual(fresh["usb_wifi"][0]["last_seen"], self.ts + 5100)
            self.assertEqual(adm.record_here()["record"], fresh)
            self.assertEqual(os.stat(adm.RECORD_SELF).st_mode & 0o777, 0o600)

    def test_moving_between_machines_uses_observation_times_not_heartbeat_or_record_age(self):
        def machine(name, ts):
            history = r.usb_wifi_history([], {self.card, ("1234:eeee", "")}, ts)
            rec = dict(record(), machine=name, usb_wifi=history)
            return r.clean_record(rec, name)

        first = machine("birchbox", self.ts)
        second = machine("oakbox", self.ts + 600)
        docs = r.views("birchbox", {"birchbox": (NOW, first), "oakbox": (self.ts + 600, second)},
                       ["ada", "alice"], {"ada"}, NOW)
        summary = r.summary(docs["ada"], NOW)
        self.assertIn("last seen on oakbox at " + r.when(self.ts + 600), summary)
        self.assertEqual(summary.count(self.card[1]), 1)
        self.assertEqual(summary.count("individual adapter unknown"), 2)
        self.assertIn("last seen on birchbox at " + r.when(self.ts), r.render(docs["ada"], "birchbox", NOW))
        self.assertNotIn("USB Wi-Fi", r.summary(docs["alice"], NOW))
        roster = sbfed.build_roster("birchbox", "primary", {}, 1, NOW, record=r.public_copy(first),
                                   record_sha=r.digest(first))
        for source in (docs["alice"], roster):
            for private in ("usb_wifi", self.card[0], self.card[1]):
                self.assertNotIn(private, json.dumps(source))
        same = machine("oakbox", self.ts)
        docs["ada"]["machines"]["oakbox"]["record"] = same
        self.assertIn("last seen on birchbox, oakbox", r.summary(docs["ada"], NOW))

    def test_first_install_and_join_use_the_private_record_channel(self):
        adm = importlib.import_module("sbadminfed")
        with tempfile.TemporaryDirectory() as root, \
                mock.patch.object(adm, "RECORD_SELF", os.path.join(root, "records", "self.json")), \
                mock.patch.object(r, "usb_wifi", return_value={self.card}), mock.patch.object(time, "time", return_value=self.ts):
            new = adm.save_record(record(), None)
            self.assertEqual(new["usb_wifi"][0]["last_seen"], self.ts)
            roster = {"ts": self.ts, "record": r.public_copy(new), "record_sha": r.digest(new)}
            self.assertNotIn("usb_wifi", roster["record"])
            peers = {}
            with mock.patch.object(adm, "power_ask", return_value=adm.record_here()) as ask:
                self.assertEqual(adm.record_full({}, "birchbox", roster, peers, self.ts), new)
                self.assertEqual(ask.call_args.args, ({}, "birchbox", "record"))
                self.assertEqual(adm.record_full({}, "birchbox", roster, peers, self.ts + 7200), new)
                ask.assert_called_once()
            self.assertIsNone(adm.record_full({}, "birchbox", roster, {}, self.ts + 7200))

    def test_bounded_history_and_malformed_peer_data(self):
        rows = []
        for i in range(r.MAX_USB_WIFI + 5):
            rows = r.usb_wifi_history(rows, {(f"1234:{i:04x}", "")}, self.ts + i)
        self.assertEqual(len(rows), r.MAX_USB_WIFI)
        self.assertEqual(rows[-1]["last_seen"], self.ts + 5)
        valid = rows[0]
        raw = [None, "x", dict(valid, usb="x\nname"), dict(valid, mac=["x"]),
               dict(valid, last_seen=True), dict(valid, last_seen=10 ** 16), dict(valid, password="omit")]
        clean = r.clean_record(dict(record(), usb_wifi=raw), "birchbox")
        self.assertEqual(clean["usb_wifi"], [valid])
        self.assertNotIn("usb_wifi", r.clean_record(dict(record(), usb_wifi="bad"), "birchbox"))


class Views(unittest.TestCase):
    def test_build_drops_bad_account_names(self):
        self.assertNotIn("../evil", record()["accounts"])

    def test_owner_sees_all(self):
        rec = record()
        self.assertEqual(r.view(rec, "ada", True), rec)

    def test_friend_sees_own_only(self):
        v = r.view(record(), "alice", False)
        self.assertEqual(list(v["accounts"]), ["alice"])
        self.assertNotIn("serial", v["hardware"])
        self.assertNotIn("board_serial", v["hardware"])
        self.assertNotIn("serial", v["drives"][0])
        self.assertNotIn("mac", v["network"]["interfaces"][0])
        for k in ("wifi_ssid", "wake_mac"):
            self.assertNotIn(k, v["network"])
        for k in ("fstab", "devices"):
            self.assertNotIn(k, v)
        self.assertNotIn("host_keys", v["access"])
        self.assertNotIn("keeps_backups_for", v["treehouse"])
        text = json.dumps(v)
        for secret in ("HWSERIAL", "SER123", "aa:bb:cc", "HomeNet", "bob bot", "laptop1"):
            self.assertNotIn(secret, text)
        self.assertIn("alice-mbp", text)

    def test_friend_view_drops_change_key(self):
        rec = dict(record(), key="1|x|birchbox|primary|False|['birchbox=100.64.0.2']|/srv/backup")
        self.assertNotIn("key", r.view(rec, "alice", False))
        self.assertIn("key", r.view(rec, "ada", True))

    def test_friend_with_no_account_there(self):
        self.assertEqual(r.view(record(), "carol", False)["accounts"], {})

    def test_views_and_laptops(self):
        docs = r.views("birchbox", {"birchbox": (NOW, record()), "oakbox": (NOW - 7200, record())},
                       ["ada", "alice"], {"ada"}, NOW)
        self.assertTrue(docs["ada"]["owner"])
        self.assertTrue(docs["alice"]["machines"]["birchbox"]["here"])
        self.assertFalse(docs["alice"]["machines"]["oakbox"]["here"])
        laps = r.laptops_of(docs["ada"])
        self.assertEqual([(x["account"], x["name"]) for x in laps], [("alice", "alice-mbp")])  # newest once
        self.assertEqual(r.laptops_of(docs["ada"], "bob"), [])

    def test_friend_never_sees_backup_folder(self):
        rec = record(treehouse={"backup": {"where": "sftp:ada@nas.example.net:/srv/b", "error": "at /srv/b: denied",
                                           "last_ok": NOW}, "backup_repo": "sftp:ada@nas.example.net:/srv/b"})
        v = r.view(rec, "alice", False)
        self.assertNotIn("/srv/b", json.dumps(v))
        self.assertTrue(any("backed up hourly (" in s for s in r.recovery(v, [], True)))
        self.assertEqual(r.view(record(), "alice", False)["treehouse"]["backup"]["where"], "oakbox")

    def test_bad_peer_record_never_breaks_views(self):
        bad = {"v": 1, "machine": "oakbox", "hardware": ["x"], "drives": "y", "network": {"interfaces": [1, {"ipv4": 5}]},
               "about": {"os": "a\n`rm -rf`", "nested": {"x": 1}}, "fstab": [{"where": "/"}], "devices": [{}],
               "accounts": {"alice": {"servers": "z", "laptops": [{"name": "m", "ts": float("inf")}]}, "../x": {}}}
        c = r.clean_record(bad, "oakbox")
        self.assertNotIn("hardware", c)
        self.assertNotIn("\n", c["about"]["os"])
        self.assertNotIn("`", c["about"]["os"])
        v = r.view(c, "alice", False)
        self.assertEqual(v["accounts"]["alice"]["laptops"][0]["name"], "m")
        r.render({"machines": {"oakbox": {"ts": 0, "record": c}}}, "oakbox", now=NOW)

    def test_clean_record(self):
        rec = record()
        self.assertEqual(r.clean_record(rec, "birchbox"), rec)
        self.assertIsNone(r.clean_record(rec, "oakbox"))  # signed for another machine
        self.assertIsNone(r.clean_record({"v": 99, "machine": "birchbox"}, "birchbox"))
        self.assertIsNone(r.clean_record("x", "birchbox"))


class Text(unittest.TestCase):
    def doc(self, ts):
        rec = record()
        return {"machines": {"birchbox": {"ts": ts, "here": False, "record": rec},
                             "oakbox": {"ts": NOW, "here": True, "record": record()}}}

    def test_down_machine_gets_steps(self):
        t = r.render(self.doc(NOW - 3 * 3600), "birchbox", now=NOW)
        self.assertIn("not heard from since", t)
        self.assertIn("## Bring it back", t)
        self.assertIn("box wake birchbox", t)
        self.assertIn("root@100.64.0.2", t)      # the rescue system
        self.assertIn("ssh -p 2222 root@ADDRESS", t)
        self.assertIn("backed up hourly to oakbox", t)
        self.assertIn("main machine", t)
        self.assertIn("Tailscale only", t)
        self.assertIn("server site: my site", t)

    def test_answering_machine_has_no_steps(self):
        t = r.render(self.doc(NOW - 60), "birchbox", now=NOW)
        self.assertIn("answering", t)
        self.assertNotIn("Bring it back", t)

    def test_no_wake_without_cable(self):
        rec = record(network={"interfaces": []})
        steps = r.recovery(rec, [], True)
        self.assertIn("can't be turned on over the network", steps[0])

    def test_start_steps_fit_the_nixos_boot_chain(self):
        steps = "\n".join(r.recovery(record(), [], True))
        for old in ("dracut", "press `e`", "rd.hostonly", "initramfs", "previous kernel"):   # the menu's editor is off
            self.assertNotIn(old, steps)
        self.assertIn("fe80::a8bb:ccff:fedd:eeff", steps)
        self.assertNotIn("waits for a drive", steps)
        gone = r.fstab("/dev/disk/by-uuid/1111-2222 / ext4 defaults 0 1\n"
                       "/dev/disk/by-uuid/dead-beef /data ext4 nofail,noatime 0 2\n"
                       "/dev/disk/by-uuid/feed-f00d /srv/films ext4 defaults 0 2\n/swap.treehouse none swap defaults 0 0\n")
        steps = "\n".join(r.recovery(record(fstab=gone), [], True))
        self.assertIn("(for /srv/films)", steps)     # not /data: a start goes on without it
        boot = {"firmware": "BIOS (legacy)", **r.start_facts({"earlySsh": 0, "rescue": True, "asksAtStart": [{"name": "root"}]})}
        steps = "\n".join(r.recovery(record(boot=boot), [], True))
        self.assertNotIn("ssh -p", steps)
        self.assertNotIn("root@100.64.0.2", steps)   # its Tailscale sign-in is on the locked drive
        self.assertEqual(r.start_facts(None), {})

    def test_no_backup(self):
        steps = r.recovery(record(treehouse={}), [], True)
        self.assertTrue(any("no backup" in s for s in steps))

    def test_summary_and_unknown(self):
        d = self.doc(NOW - 3 * 3600)
        s = r.summary(d, now=NOW)
        self.assertIn("birchbox: NOT HEARD FROM", s)
        self.assertIn("oakbox: this machine", s)
        self.assertIn("laptop alice-mbp", s)
        self.assertIn("No record", r.render(d, "elmbox"))

    def test_laptop(self):
        lp = r.clean_laptop({"name": "ada-laptop", "os": "Linux\nwith\x1bnewline", "password": "x", "ts": NOW})
        self.assertNotIn("password", lp)
        self.assertNotIn("\n", lp["os"])
        self.assertIsNone(r.clean_laptop({"name": "../x"}))
        self.assertIsNone(r.clean_laptop([1]))
        t = r.render_laptop(dict(lp, account="ada", via="oakbox"), now=NOW)
        self.assertIn("Laptop ada-laptop", t)


class Roster(unittest.TestCase):
    def test_roster_carries_only_friend_copy(self):
        rec = record()
        doc = sbfed.build_roster("birchbox", "primary", {}, 1, NOW, record=r.public_copy(rec), record_sha=r.digest(rec))
        self.assertEqual(doc["record"]["machine"], "birchbox")
        self.assertEqual(doc["record_sha"], r.digest(rec))
        text = json.dumps(doc)  # rosters are readable by every account on every machine
        for secret in ("HWSERIAL", "SER123", "aa:bb:cc", "HomeNet", "alice api", "alice-mbp", "UUID=1111"):
            self.assertNotIn(secret, text)
        ok, why = sbfed.check_roster(doc, "birchbox", 0, NOW)
        self.assertTrue(ok, why)

    def test_too_big_is_left_out(self):
        big = dict(record(), filler="x" * (sbfed.MAX_BYTES))
        self.assertNotIn("record", sbfed.build_roster("birchbox", "primary", {}, 1, NOW, record=big))

    def test_build_shrinks(self):
        srv = [{"name": f"s{i}", "about": "a" * 200, "exec": "e" * 300, "workdir": "w" * 200} for i in range(60)]
        rec = record(devices=[{"name": "d" * 60, "ips": ["100.64.0.1"]}] * 40,
                     fstab=[{"what": "x" * 120, "where": "/", "fstype": "ext4", "options": "o" * 120}] * 40,
                     accounts={f"u{i}": {"role": "friend", "servers": srv} for i in range(20)})
        self.assertLessEqual(len(json.dumps(rec)), r.MAX_RECORD_BYTES)
        self.assertIn("servers' commands and folders", rec["trimmed"])


class Files(unittest.TestCase):
    def test_account_facts_never_follow_links(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, "elsewhere"))
            os.makedirs(os.path.join(home, ".config", "systemd"))
            os.symlink(os.path.join(home, "elsewhere"), os.path.join(home, ".config", "systemd", "user"))
            with open(os.path.join(home, "elsewhere", "sb-x.service"), "w") as f:
                f.write("[Service]\nExecStart=/bin/true\n")
            a = r.account_facts("alice", os.getuid(), home, {}, [], lambda *x: {}, lambda *x: None)
            self.assertEqual(a["servers"], [])

    def test_account_facts(self):
        with tempfile.TemporaryDirectory() as home:
            u = os.path.join(home, ".config", "systemd", "user")
            os.makedirs(u)
            for n in ("sb-web.service", "sb-t3.service", "other.service"):
                open(os.path.join(u, n), "w").close()
            lap = os.path.join(home, ".config", "treehouse", "laptops")
            os.makedirs(lap)
            with open(os.path.join(lap, "mbp.json"), "w") as f:
                json.dump({"name": "mbp", "os": "macOS"}, f)

            def read(h, parts, uid):
                with open(os.path.join(h, *parts)) as f:
                    return f.read()
            a = r.account_facts("alice", os.getuid(), home, {"home_box": "oakbox", "t3_port": 20000},
                                [{"unit": "sb-web.service"}, {"kind": "database", "names": ["pg"]}],
                                lambda h, n, uid: {"about": "the site", "port": "3000"}, read, role="friend")
        self.assertEqual([s["name"] for s in a["servers"]], ["web"])
        self.assertTrue(a["servers"][0]["running"])
        self.assertEqual(a["containers"], ["pg"])
        self.assertEqual(a["t3_port"], 20000)
        self.assertEqual(a["laptops"][0]["name"], "mbp")


class Slow(unittest.TestCase):
    def test_sleeping_drive_left_asleep_and_failing_one_read(self):
        seen = []

        def run_rc(argv, timeout):
            seen.append(argv)
            if argv[-1] == "/dev/sda":
                return 2, "Device is in STANDBY mode, exit(2)\n"
            return 8 | 64, "SMART overall-health self-assessment test result: FAILED!\n"  # failing: still read
        with tempfile.TemporaryDirectory() as boot:
            out = r.collect_slow([{"dev": "/dev/sda"}, {"dev": "/dev/sdb"}], boot, run_rc=run_rc)
        self.assertTrue(all(a[1:3] == ["-n", "standby"] for a in seen))
        self.assertEqual(out["smart"], {"/dev/sdb": {"health": "FAILED!"}})


class Daily(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.adm = importlib.import_module("sbadminfed")

    def test_every(self):
        self.assertEqual(r.every_s({}), 86400)
        self.assertEqual(r.every_s({"RECORD_EVERY_HOURS": "6"}), 6 * 3600)
        self.assertEqual(r.every_s({"RECORD_EVERY_HOURS": "0"}), 3600)
        self.assertEqual(r.every_s({"RECORD_EVERY_HOURS": "x"}), 86400)

    def test_change_key(self):
        with tempfile.TemporaryDirectory() as d:
            k1 = r.change_key({"BOXES": "a=1 b=2"}, "a", "primary", False, d)
            self.assertEqual(k1, r.change_key({"BOXES": "b=2  a=1"}, "a", "primary", False, d))
            self.assertNotEqual(k1, r.change_key({"BOXES": "a=1 b=2"}, "a", "secondary", False, d))
            open(os.path.join(d, "initrd.img-7.1"), "w").close()  # a new startup file: made again at once
            self.assertNotEqual(k1, r.change_key({"BOXES": "a=1 b=2"}, "a", "primary", False, d))

    def test_the_version_is_what_runs(self):
        up = {"version": "nixos-v3.0.0", "commit_full": "abc1234" + "0" * 33}
        for runs, says in (("abc1234", "nixos-v3.0.0"), ("def5678", "def5678"), ("", "nixos-v3.0.0")):
            with mock.patch.multiple(self.adm.sb, read_json=lambda *a: up, tailscale_status=lambda: {}), \
                    mock.patch.object(r.sbdistro, "nixos_commit", lambda s=None, runs=runs: runs), \
                    mock.patch.object(r, "_run", lambda *a, **k: ""), tempfile.TemporaryDirectory() as d:
                self.assertEqual(r.collect(self.adm.sb, dict(self.adm.sb.DEFAULTS), "birchbox", "primary", d)["about"]["version"], says)
        keys = set()
        for runs in ("abc1234", "def5678"):
            with mock.patch.object(r.sbdistro, "nixos_commit", lambda s=None, runs=runs: runs):
                keys.add(r.change_key({}, "a", "primary", False, "/nonexistent"))
        self.assertEqual(len(keys), 2)          # made again after a switch, not after a day

    def test_a_laptop_report_makes_the_record_again_at_once(self):
        """`box laptop report` says every machine has it within 5 minutes; the same report again changes nothing."""
        with tempfile.TemporaryDirectory() as state, tempfile.TemporaryDirectory() as home:
            made = []

            def fed_sync():
                with mock.patch.multiple(self.adm, RECORD_SELF=os.path.join(state, "self.json"),
                                         public_tunnel=lambda cfg: False), \
                        mock.patch.object(self.adm.os, "geteuid", lambda: 0), \
                        mock.patch.object(self.adm.sb, "limited_accounts", lambda cfg: {"alice": (os.getuid(), {})}), \
                        mock.patch.object(self.adm.sb, "owner_account", lambda cfg: None), \
                        mock.patch.object(self.adm.sb, "port_range", lambda cfg, uid: (20000, 20009)), \
                        mock.patch.object(self.adm.pwd, "getpwnam", lambda n: mock.Mock(pw_dir=home)), \
                        mock.patch.object(self.adm.sbrunning, "running", lambda *a: []), \
                        mock.patch.object(self.adm.sbrecord, "usb_wifi", lambda: set()), \
                        mock.patch.object(self.adm.sbrecord, "slow_key", lambda d: "k"), \
                        mock.patch.object(self.adm.sbrecord, "collect", lambda sb, cfg, me, role, st, extra: made.append(
                            [lp["name"] for lp in extra["accounts"]["alice"]["laptops"]]) or {"ts": time.time()}):
                    self.adm.record_self({"ADMIN_USERS": ""}, "birchbox", "primary")

            def report(name, ts, **more):
                d = os.path.join(home, ".config", "treehouse", "laptops")
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, name + ".json"), "w") as f:
                    json.dump({"name": name, "ts": ts, **more}, f)
            for change, want in ((None, 1), (None, 1), (lambda: report("alice-mbp", 100), 2), (None, 2),
                                 (lambda: report("alice-mbp", 200), 2), (lambda: report("alice-mbp", 300, os="macOS"), 3)):
                if change:
                    change()
                fed_sync()
                self.assertEqual(len(made), want)
        self.assertEqual(made, [[], ["alice-mbp"], ["alice-mbp"]])

    def test_slow_key_same_in_another_process(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "initrd.img-7.0"), "w").close()
            code = f"import sys; sys.path.insert(0, {os.path.join(ROOT, 'lib')!r}); import sbrecord; " \
                   f"print(sbrecord.slow_key({d!r}))"
            keys = {subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True,
                                   env=dict(os.environ, PYTHONHASHSEED=str(seed))).stdout for seed in (1, 2)}
            self.assertEqual(keys, {r.slow_key(d) + "\n"})


class Views2(unittest.TestCase):
    def test_views_not_rewritten_for_new_times(self):
        class SB:
            writes = []

            @staticmethod
            def read_json(path, default=None):
                try:
                    with open(path) as f:
                        return json.load(f)
                except OSError:
                    return default

            @classmethod
            def write_json(cls, path, data, mode=0o644, owner=None):
                cls.writes.append(os.path.basename(path))
                with open(path, "w") as f:
                    json.dump(data, f)
        ids = {"alice": (os.getuid(), os.getgid())}
        with tempfile.TemporaryDirectory() as d:
            for t in (NOW, NOW + 300):
                docs = r.views("birchbox", {"birchbox": (t, record()), "oakbox": (t - 5, record())}, ["alice"], set(), t)
                r.write_views(SB, d, docs, set(), ids)
            self.assertEqual(SB.writes.count("view-alice.json"), 1)
            doc = r.with_heard(SB.read_json(r.view_path(d, "alice")), SB.read_json(r.heard_path(d)))
            self.assertEqual(doc["machines"]["oakbox"]["ts"], NOW + 295)


if __name__ == "__main__":
    unittest.main()
