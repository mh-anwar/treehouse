"""Automatic backups (lib/sbbackupauto.py): a machine that never chose stays exactly as it is; which drives are
picked; room is checked before anything is sent; the questions between machines are signed and their secrets sealed;
the drive's password is kept elsewhere; T3's database is copied whole; the weekly test restore passes and fails.
The parts that need restic, openssl or ssh-keygen run where those are installed (the NixOS VM test has them all).
    python3 -m unittest tests.test_backup_auto -v"""

import contextlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
from test_backup import Base, LIB, ROOT, bk, load, rd, sb  # noqa: E402

auto = bk.auto
health = load("sbhealth_backup_auto", os.path.join(LIB, "sharedbox-health"))
GB = auto.GB


def disk(name, mount, children=None, **kw):
    part = {"path": f"/dev/{name}1", "type": "part", "fstype": "ext4", "mountpoints": [mount]}
    return {"name": name, "path": f"/dev/{name}", "type": "disk", "rm": False, "hotplug": False, "tran": "sata",
            "mountpoints": [], "children": children or [part], **kw}


class Unchosen(Base):
    """A config from before BACKUP_AUTO: nothing is switched on, and hand-made backups run as they did."""

    def test_an_existing_config_without_the_setting_changes_nothing(self):
        def never(*a, **kw):
            raise AssertionError("an existing machine must not get here")
        self.remote()
        now = time.time()
        for conf, verbs in (({}, []), ({"BACKUP_DIR": self.URL}, ["backup"])):
            self.conf(**conf)
            before = rd(sb.CONF_PATH)
            bk.save({"last_ok": now - 3600, "repo": self.URL, "error": ""})   # as the version before left it
            self.run.calls.clear()
            cfg = sb.load_config(sb.CONF_PATH)
            self.assertEqual(auto.mode(cfg), "")
            with mock.patch.multiple(auto, find_place=never, copy_t3=never, restore_test=never, ask_peer=never,
                                     share_pass=never, estimate=never, pick_drive=never):
                self.assertEqual(bk.cmd_run(mock.Mock(prune=False), cfg, run=self.run, now=now), 0)
            self.assertEqual(self.run.verbs(), verbs)
            self.assertEqual(rd(sb.CONF_PATH), before)
            self.assertEqual(health.backup_problems(cfg, now), [])

    def test_only_a_new_install_starts_with_it_on(self):
        self.assertEqual(auto.mode(sb.load_config(os.path.join(ROOT, "etc", "sharedbox.conf"))), "on")
        self.assertEqual(sb.DEFAULTS["BACKUP_AUTO"], "")
        install = rd(os.path.join(ROOT, "install.sh"))
        # the shipped file is only copied where there is none, and nothing else writes the setting
        self.assertIn('if [[ ! -e $ETC/sharedbox.conf ]]; then\n    do_ install -m 644 "$SRC/etc/sharedbox.conf"', install)
        code = [ln for ln in install.splitlines() if not ln.lstrip().startswith("#")]
        self.assertEqual([ln for ln in code if "BACKUP_AUTO" in ln and "$(conf_get BACKUP_AUTO)" not in ln], [])

    def test_another_machine_gets_nothing_from_one_that_never_chose_or_is_off(self):
        for value in ("", "off"):
            self.conf(BACKUP_AUTO=value)
            before = rd(sb.CONF_PATH)
            cfg = sb.load_config(sb.CONF_PATH)
            pick = lambda *a: ("/mnt/big", [])  # noqa: E731
            with mock.patch.object(auto, "free_total", lambda p: (500 * GB, 1000 * GB)):
                self.assertIs(auto.peer_step(bk, cfg, "elmbox", {"step": "room", "need": 1}, "x", self.run, pick)["auto"], False)
                with self.assertRaisesRegex(ValueError, "off there"):
                    auto.take_machine(bk, cfg, "elmbox", 1, self.run, pick)
            self.assertEqual(rd(sb.CONF_PATH), before)
            self.assertEqual(self.run.calls, [])


class Drives(unittest.TestCase):
    FSTAB = "/dev/sda1 / ext4 rw 0 1\n/dev/sdb1 /mnt/backup ext4 nofail 0 2\n/dev/sdc1 /mnt/other xfs defaults 0 2\n"

    def judge(self, disks, fstab=FSTAB, data=("/dev/sda1",), usage=(500 * GB, 1000 * GB), safe=True, need=10 * GB):
        return auto.judge_drives({"blockdevices": disks}, fstab, set(data), lambda m: usage, lambda m: safe, need)

    def test_a_permanent_second_drive_with_room(self):
        self.assertEqual(self.judge([disk("sda", "/"), disk("sdb", "/mnt/backup")]), (["/mnt/backup"], []))

    def test_never_the_files_own_drive_a_removable_one_or_one_that_comes_and_goes(self):
        root = disk("sda", "/")
        two = [root["children"][0], {"path": "/dev/sda2", "type": "part", "fstype": "ext4", "mountpoints": ["/mnt/backup"]}]
        for disks, kw, why in (
                ([disk("sda", "/", two)], {}, "same drive"),
                ([root, disk("sdb", "/mnt/backup", rm=True)], {}, "removable"),
                ([root, disk("sdb", "/mnt/backup", hotplug="1")], {}, "removable"),
                ([root, disk("sdb", "/mnt/backup", tran="usb")], {}, "removable"),
                ([root, disk("sdb", "/mnt/backup")], {"fstab": "/dev/sdb1 /mnt/backup ext4 noauto 0 0\n"}, "every start"),
                ([root, disk("sdb", "/mnt/backup")], {"fstab": ""}, "every start"),
                ([root, disk("sdb", "/mnt/backup")], {"data": ("/dev/sda1", "/dev/sdb1")}, "same drive"),   # homes on it
                ([root, disk("sdb", "/mnt/backup")], {"usage": (100 * GB, 1000 * GB)}, "nearly full"),
                ([root, disk("sdb", "/mnt/backup")], {"need": 450 * GB}, "is needed"),
                ([root, disk("sdb", "/mnt/backup")], {"safe": False}, "other accounts"),
                ([root, disk("sdb", "/mnt/backup")], {"data": ("tank/home",)}, "can't be told")):
            good, reasons = self.judge(disks, **kw)
            self.assertEqual(good, [], why)
            self.assertIn(why, " ".join(reasons))

    def test_a_volume_across_two_drives_counts_as_both(self):
        lv = {"path": "/dev/mapper/vg-lv", "type": "lvm", "fstype": "ext4", "mountpoints": ["/mnt/backup"]}
        pv = [{"path": "/dev/sda1", "type": "part", "fstype": "ext4", "mountpoints": ["/"]},
              {"path": "/dev/sda2", "type": "part", "fstype": "LVM2_member", "mountpoints": [], "children": [lv]}]
        pv2 = [{"path": "/dev/sdb1", "type": "part", "fstype": "LVM2_member", "mountpoints": [], "children": [lv]}]
        good, why = self.judge([disk("sda", "/", pv), disk("sdb", "", pv2)])
        self.assertEqual(good, [])
        self.assertIn("same drive", why[0])

    def test_system_folders_and_foreign_filesystems_are_not_even_mentioned(self):
        vfat = [{"path": "/dev/sdb1", "type": "part", "fstype": "ntfs", "mountpoints": ["/mnt/backup"]}]
        self.assertEqual(self.judge([disk("sda", "/"), disk("sdb", "/nix"), disk("sdc", "", vfat)]), ([], []))


class Room(Base):
    def test_the_estimate_follows_the_backups_own_rules(self):
        top = os.path.join(self.d, "home")
        for name, n in (("ada/code/a", 8192), ("ada/.cache/b", 1 << 20), ("ada/code/node_modules/c", 1 << 20),
                        ("ada/build/CACHEDIR.TAG", 0), ("ada/build/d", 1 << 20)):
            os.makedirs(os.path.dirname(os.path.join(top, name)), exist_ok=True)
            with open(os.path.join(top, name), "wb") as f:
                f.write(auto.CACHE_TAG if name.endswith("TAG") else b"x" * n)
        os.link(os.path.join(top, "ada/code/a"), os.path.join(top, "ada/code/same"))
        os.symlink("/", os.path.join(top, "ada/code/link"))
        real = load("sbbackupauto_real", os.path.join(LIB, "sbbackupauto.py"))
        self.assertEqual(real.estimate([top], [f"{top}/*/.cache", "node_modules"]), 8192)

    def test_nothing_is_sent_where_it_doesnt_fit(self):
        repo = os.path.join(self.d, "drive", "restic")
        with mock.patch.object(auto, "estimate", lambda *a: 95 * GB), \
                mock.patch.object(auto, "free_total", lambda p: (150 * GB, 1000 * GB)):   # 50 GB above what stays free
            self.assertEqual(self.go(repo), 1)
        self.assertEqual(self.run.calls, [])
        self.assertFalse(os.path.exists(repo))
        self.assertIn("not enough room", json.loads(rd(bk.STATE))["error"])

    def test_the_first_backup_says_since_when_it_runs(self):
        self.remote()
        self.conf(BACKUP_DIR=self.URL)
        cfg, now = sb.load_config(sb.CONF_PATH), time.time()
        bk.save({"last_ok": now - 50 * 3600, "repo": self.URL, "sent_to": ""})   # as `box backup to` leaves it
        during = []

        def run(cmd, code=1, **kw):
            if cmd[1:2] == ["backup"]:   # exclude the local help probe
                during.append(auto.notes(cfg, bk.load(), now + 7300))
                return subprocess.CompletedProcess(cmd, code, "", "")
            return self.run(cmd, **kw)
        with mock.patch.object(auto, "estimate", lambda *a: GB), mock.patch.object(auto, "ask_peer", lambda *a, **kw: {}), \
                mock.patch.object(bk, "reachable", lambda *a, **kw: True):
            bk.cmd_run(mock.Mock(prune=False), cfg, run=run, now=now)
            bk.cmd_run(mock.Mock(prune=False), cfg, run=run, now=now + 3600)
            self.assertEqual(bk.load()["first"]["since"], int(now))   # a failed attempt doesn't start the day again
            bk.cmd_run(mock.Mock(prune=False), cfg, run=lambda c, **kw: run(c, 0, **kw), now=now + 7200)
            bk.cmd_run(mock.Mock(prune=False), cfg, run=lambda c, **kw: run(c, 0, **kw), now=now + 7300)
        self.assertEqual(len(during), 4)
        for said in during[:3]:
            self.assertIn("The first backup to birchbox started 2 hours ago", " ".join(said))
        self.assertEqual((during[3], "first" in bk.load()), ([], False))

    def test_the_keepers_answer_counts_and_silence_doesnt(self):
        self.conf(BACKUP_AUTO="on")
        cfg = sb.load_config(sb.CONF_PATH)

        def why(answer, st):
            return auto.no_room(bk, cfg, dict(st, need=20 * GB, need_at=time.time()), self.URL, "rest", time.time(),
                                lambda *a, **kw: answer)
        self.assertIn("birchbox", why({"room": 5 * GB}, {}))
        self.assertEqual(why({"room": 25 * GB}, {}), "")
        self.assertEqual(why({"error": "off"}, {}), "")
        self.assertEqual(why({"room": 5 * GB}, {"sent_to": self.URL}), "")    # there already: only the new files go
        self.assertIn("no room left", why({"room": 0}, {"sent_to": self.URL}))

        self.assertIn("storage limit", why({"room": 0, "limited": True}, {"sent_to": self.URL}))

    def test_two_machines_that_ask_together_dont_get_the_same_room(self):
        d = os.path.join(self.d, "drive", "machines")
        os.makedirs(d)
        open(os.path.join(d, bk.SERVE_MARK), "w").close()
        self.conf(BACKUP_AUTO="on", BACKUP_SERVE_DIR=d)
        bk.write_secret_json(os.path.join(bk.SERVE_ETC, "elmbox.json"),
                             {"user": "elmbox", "repo_password": "x", "allowed": True, "need": 150 * GB})
        cfg = sb.load_config(sb.CONF_PATH)
        with mock.patch.object(auto, "free_total", lambda p: (300 * GB, 1000 * GB)), \
                mock.patch.object(bk, "serve_max_bytes", lambda *a: 1000 * GB):
            self.assertEqual(auto.room_here(bk, cfg, "oakbox", 0)[0], 50 * GB)
            self.assertEqual(auto.room_here(bk, cfg, "elmbox", 0)[0], 200 * GB)
            with self.assertRaisesRegex(ValueError, "is needed"):
                auto.take_machine(bk, cfg, "oakbox", 100 * GB, self.run)

    def test_a_machine_set_up_again_may_send_backups_and_a_denied_one_not(self):
        d = os.path.join(self.d, "drive", "machines")
        os.makedirs(d)
        open(os.path.join(d, bk.SERVE_MARK), "w").close()
        self.conf(BACKUP_AUTO="on", BACKUP_SERVE_DIR=d)
        cfg = sb.load_config(sb.CONF_PATH)
        path = os.path.join(bk.SERVE_ETC, "elmbox.json")
        with mock.patch.object(auto, "room_here", lambda *a: (300 * GB, d, "")), mock.patch.object(bk, "serve_apply", lambda *a: None), \
                mock.patch.object(bk, "serve_key", lambda n: "key"):
            for denied_before, ok in ((False, True), (True, False)):
                bk.write_secret_json(path, {"user": "elmbox", "repo_password": "x", "password": "old", "allowed": True})
                if denied_before:
                    bk.serve_deny("elmbox")
                bk.serve_deny("elmbox", new_password=True)         # the machine was removed or replaced
                self.assertNotEqual(bk.read_secret_json(path)["password"], "old")
                if ok:
                    self.assertEqual(auto.take_machine(bk, cfg, "elmbox", GB, self.run), "key")
                    self.assertTrue(bk.read_secret_json(path)["allowed"])
                else:
                    with self.assertRaisesRegex(ValueError, "told not to"):
                        auto.take_machine(bk, cfg, "elmbox", GB, self.run)


class Finding(Base):
    def setUp(self):
        super().setUp()
        self.conf(BACKUP_AUTO="on")
        self.cfg = sb.load_config(sb.CONF_PATH)

    def find(self, ask, pick=("", [])):
        return auto.find_place(bk, self.cfg, time.time(), self.run, ask, lambda *a: pick)

    def test_nowhere_is_said_once_and_is_no_failure(self):
        cfg = self.find(lambda cfg, peer, step, **kw: {"auto": False, "room": 0})
        self.assertEqual(cfg["BACKUP_DIR"] if "BACKUP_DIR" in cfg else "", "")
        self.assertEqual(self.events, [])
        d = bk.status_data(self.run, live=False)
        self.assertEqual(d["line"], "Backups: on, waiting for somewhere to put them")
        self.assertIn("birchbox: automatic backups are off there", bk.status_text(d))
        self.assertNotIn("error", {k for k, v in bk.load().items() if v})
        self.assertEqual(health.backup_problems(cfg), [])

    def test_a_drive_here_comes_first(self):
        mount = os.path.join(self.d, "drive")
        os.makedirs(mount)
        cfg = self.find(None, (mount, []))
        self.assertEqual(cfg["BACKUP_DIR"], os.path.join(mount, auto.FOLDER, "own-oakbox"))

    def test_a_folder_that_isnt_treehouses_is_left_alone(self):
        mount = os.path.join(self.d, "drive")
        os.makedirs(os.path.join(mount, "elsewhere"))
        os.symlink("elsewhere", os.path.join(mount, auto.FOLDER))
        self.find(lambda *a, **kw: {}, (mount, []))
        self.assertIn("isn't treehouse's", bk.load()["auto"]["why"])
        self.assertEqual(sb.load_config(sb.CONF_PATH).get("BACKUP_DIR", ""), "")

    def test_off_gives_up_what_it_found_and_keeps_what_was_set_by_hand(self):
        self.conf(BACKUP_DIR="/mnt/backup/restic")
        self.assertIn("set up by hand go on", auto.switch(bk, False, "ada", self.run))
        self.assertEqual(sb.load_config(sb.CONF_PATH)["BACKUP_DIR"], "/mnt/backup/restic")
        bk.save(dict(bk.load(), auto={"repo": "/mnt/backup/restic"}))
        self.assertIn("stay at", auto.switch(bk, False, "ada", self.run))
        cfg = sb.load_config(sb.CONF_PATH)
        self.assertEqual((cfg["BACKUP_DIR"], auto.mode(cfg)), ("", "off"))
        self.assertEqual(auto.line(cfg, bk.load()), "Backups: off")
        self.assertEqual(auto.notes(cfg, bk.load()), [])


@unittest.skipUnless(shutil.which("openssl") and shutil.which("ssh-keygen"), "needs openssl and ssh-keygen")
class BetweenMachines(Base):
    """oakbox asks birchbox: the real signing and sealing, both ends in this process."""

    def setUp(self):
        super().setUp()
        bk.shutil.which = self.saved_sb[3]   # the real openssl
        self.conf(BACKUP_AUTO="on")
        self.cfg = sb.load_config(sb.CONF_PATH)
        import sbadmincore
        import sbadminpower
        import sbfed
        key = os.path.join(self.d, "birch")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
        signers = os.path.join(self.d, "signers")
        with open(signers, "w") as f:
            f.write(sbfed.signer_line("birchbox", rd(key + ".pub")) + "\n")
        self.wires = []

        def power_ask(cfg, peer, op, args=None, by="", timeout=20, **kw):
            res = auto.answer_peer(bk, cfg, "birchbox", "oakbox", json.loads(json.dumps(args)), by, self.run)
            self.wires.append(json.dumps([args, res]))
            return self.tamper(res)
        self.tamper = lambda res: res
        for obj, name, value in ((sbadmincore, "FED_KEY", key), (sbadmincore, "FED_SIGNERS", signers),
                                 (sbadminpower, "power_ask", power_ask), (auto, "KEPT_ETC", os.path.join(self.d, "kept"))):
            p = mock.patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)

    def test_the_drives_password_goes_to_the_other_machine_sealed_and_comes_back(self):
        with open(bk.PASS_FILE, "w") as f:
            f.write("a-long-random-password\n")
        st = {}
        auto.share_pass(bk, self.cfg, st, "/mnt/backup/own", 1e9)
        self.assertEqual((st["pass"]["on"], auto.pass_untold(st)), (["birchbox"], False))
        self.assertFalse(any("a-long-random-password" in w for w in self.wires))
        self.assertEqual(auto.kept_passes(bk, "oakbox")[0]["password"], "a-long-random-password")
        self.assertEqual(os.stat(os.path.join(auto.KEPT_ETC, "oakbox.json")).st_mode & 0o777, 0o600)
        n = len(self.wires)
        auto.share_pass(bk, self.cfg, st, "/mnt/backup/own", 1e9 + 90000)
        self.assertEqual(len(self.wires), n)   # it has it: nothing more to send
        os.unlink(bk.PASS_FILE)                 # the system drive died; this machine is installed again
        with mock.patch.object(auto, "opens", lambda bk, repo, run, password=None: password == "a-long-random-password"):
            self.assertTrue(auto.fetch_pass(bk, self.cfg, "/mnt/backup/own", auto.ask_peer, self.run))
        self.assertEqual(rd(bk.PASS_FILE), "a-long-random-password\n")

    def test_only_a_signed_answer_to_this_question_counts(self):
        ask = lambda: auto.ask_peer(self.cfg, "birchbox", "cert")  # noqa: E731
        self.assertIn("cert", ask())
        old = []
        self.tamper = lambda res: old.append(res) or res
        ask()
        self.tamper = lambda res: old[0]
        self.assertIn("isn't for this question", ask()["error"])
        self.tamper = lambda res: {"ok": True, "signed": dict(res["signed"], doc=res["signed"]["doc"].replace("CERT", "CURT"))}
        self.assertIn("bad signature", ask()["error"])
        self.tamper = lambda res: {"ok": True, "cert": "x"}
        self.assertIn("error", ask())


class PasswordAlone(Base):
    def test_with_no_other_machine_the_owner_is_told_until_they_have_looked(self):
        self.conf(BOXES="", BACKUP_DIR="/mnt/backup/own")
        with open(bk.PASS_FILE, "w") as f:
            f.write("pw-pw-pw-pw\n")
        cfg, st = sb.load_config(sb.CONF_PATH), {}
        auto.share_pass(bk, cfg, st, "/mnt/backup/own", 1e9)
        self.assertTrue(auto.pass_untold(st))
        self.assertIn("only on this machine's system drive", auto.notes(cfg, st)[0])
        self.assertNotIn("pw-pw", json.dumps(st))
        bk.save(st)
        self.assertEqual(auto.show_pass(bk, "ada"), "pw-pw-pw-pw")
        st = bk.load()
        auto.share_pass(bk, cfg, st, "/mnt/backup/own", 1e9 + 1e6)
        self.assertEqual((auto.pass_untold(st), auto.notes(cfg, st)), (False, []))


class T3Copy(unittest.TestCase):
    def test_moved_site_keeps_both_databases_and_uses_the_account_identity(self):
        with tempfile.TemporaryDirectory() as root:
            site = os.path.realpath(root) + "/moved"
            os.mkdir(site)
            pw = mock.Mock(pw_name="ada", pw_dir=root, pw_uid=os.getuid())
            cfg = {"OWNER_T3_PORT": "3773", "OWNER_SITE_T3": "3775 " + site}
            with mock.patch.object(sb, "limited_accounts", return_value={"ada": ()}), \
                    mock.patch.object(sb, "owner_account", return_value=pw), mock.patch.object(auto.pwd, "getpwnam", return_value=pw):
                self.assertEqual(list(auto.t3_sources(cfg)), [("ada", pw, os.path.join(root, auto.T3_DB)),
                                                             ("ada@site", pw, os.path.join(site, auto.T3_DB))])
                self.assertEqual(len(list(auto.t3_sources(dict(cfg, OWNER_SITE_T3="3775 " + root)))), 1)
                pw.pw_uid += 1
                with self.assertRaises(ValueError):
                    list(auto.t3_sources(cfg))

    def test_no_delay_on_healthy_drives_and_bounded_delay_on_stalls(self):
        step = auto._yield_on_stalls()
        with mock.patch.object(auto.sb, "read_psi") as read, mock.patch.object(time, "sleep") as pause:
            for reading in ({}, {"full": 24.9}):
                read.return_value = reading
                step()
            pause.assert_not_called()
            read.return_value = {"full": 25}
            for _ in range(1600):
                step()
            read.assert_called_with("io", include_recent=True)
            self.assertEqual(pause.call_count, 1500)
            pause.assert_called_with(0.04)

    def test_stalled_backup_yields_to_a_writer_only_in_wal_mode(self):
        self.enterContext(mock.patch.object(auto, "free_total", return_value=(80 * GB, 100 * GB)))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sb, "read_psi", return_value={"full": 25}), \
                mock.patch.object(time, "sleep") as pause:
            src, dst = os.path.join(d, "statev2.sqlite"), os.path.join(d, "copy")
            with contextlib.closing(sqlite3.connect(src, isolation_level=None, timeout=0)) as con:
                con.executescript("""
                    PRAGMA journal_mode=WAL;
                    PRAGMA wal_autocheckpoint=0;
                    CREATE TABLE t (x);
                    INSERT INTO t VALUES (zeroblob(4194304));
                """)
                # Commit while the backup has its first chunk. Only the live history should change.
                pause.side_effect = lambda _: con.execute("INSERT INTO t VALUES ('later')")
                self.assertEqual(auto.copy_db(src, dst), 0)
                self.assertGreater(con.execute("SELECT count(*) FROM t").fetchone()[0], 1)
                auto.check_db(dst)
                with contextlib.closing(sqlite3.connect(f"file:{dst}?immutable=1", uri=True)) as c:
                    self.assertEqual(c.execute("SELECT length(x) FROM t").fetchall(), [(4194304,)])

                pause.reset_mock(side_effect=True)
                self.assertEqual(con.execute("PRAGMA journal_mode=DELETE").fetchone(), ("delete",))
                self.assertEqual(auto.copy_db(src, dst + ".rollback"), 0)
                pause.assert_not_called()

                was = os.stat(dst).st_ino
                os.utime(dst, (time.time() + 5,) * 2)
                self.assertEqual(auto.copy_db(src, dst), 0)
                self.assertEqual(os.stat(dst).st_ino, was)


@unittest.skipUnless(shutil.which("restic"), "needs restic")
class RestoreTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(auto, "free_total", return_value=(80 * GB, 100 * GB)))
        d = self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        self.repo, self.src = os.path.join(d, "repo"), os.path.join(d, "src")
        copies = os.path.join(self.src, "t3")
        os.makedirs(os.path.join(copies, "ada"))
        for i in range(30):
            with open(os.path.join(self.src, f"f{i}"), "wb") as f:
                f.write(os.urandom(5000))
        with contextlib.closing(sqlite3.connect(os.path.join(copies, "ada", "statev2.sqlite"))) as con:
            con.execute("CREATE TABLE t (x)")
            con.commit()
        for name, value in (("T3_COPIES", copies), ("TEST_DIR", os.path.join(d, "test"))):
            p = mock.patch.object(auto, name, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(sb, "owner_account", lambda cfg: mock.Mock(pw_name="ada"))
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(sb, "log_event", lambda *a, **kw: self.events.append(a[0]))
        self.events = []
        p.start()
        self.addCleanup(p.stop)
        self.env = dict(os.environ, RESTIC_REPOSITORY=self.repo, RESTIC_PASSWORD="x", RESTIC_CACHE_DIR=os.path.join(d, "c"))
        for cmd in (["init"], ["backup", self.src]):
            subprocess.run(["restic", "-q", *cmd], env=self.env, check=True, capture_output=True)

    def test_run(self):
        st = {}

        def go(now=1e9):
            return auto.restore_test(bk, {}, st, self.repo, self.env, now, host=socket.gethostname())
        t = go()
        self.assertEqual((t.get("error"), t["ok"], t["files"], t["t3"]), (None, True, auto.TEST_FILES, True))
        self.assertFalse(os.path.exists(auto.TEST_DIR))
        self.assertFalse(auto.test_due(st, self.repo, 1e9 + 6 * 86400))
        self.assertTrue(auto.test_due(st, self.repo, 1e9 + 7 * 86400))
        # files that changed since are nobody's fault
        for i in range(30):
            with open(os.path.join(self.src, f"f{i}"), "ab") as f:
                f.write(b"more")
        self.assertEqual(go()["files"], 0)
        # what lies in the repository is damaged
        for root, _d, files in os.walk(os.path.join(self.repo, "data")):
            for f in files:
                p = os.path.join(root, f)
                os.chmod(p, 0o600)
                n = os.path.getsize(p)
                with open(p, "r+b") as fh:
                    fh.write(os.urandom(max(1, n - 200)))
        t = go(1e9 + 8 * 86400)
        self.assertIs(t["ok"], False)
        self.assertEqual(t["good"], 1e9)
        self.assertFalse(os.path.exists(auto.TEST_DIR))
        go(1e9 + 9 * 86400)
        self.assertEqual(self.events, ["backup_test_failed"])   # said once
        st["repo"] = self.repo
        cfg = {"BACKUP_DIR": self.repo, "BACKUP_AUTO": "on"}
        self.assertIn("failed", auto.line(cfg, st))
        self.assertIn("may not be usable", " ".join(auto.notes(cfg, st)))


class HowOften(Base):
    """BACKUP_EVERY_HOURS: the timer looks every hour, a backup runs only when one is due."""

    def at(self, day, hour, minute=2):
        return time.mktime((2030, 1, day, hour, minute, 0, 0, 0, -1))

    def ran(self, now, **conf):
        """Did the timer's run at `now` make a backup?"""
        self.run.calls.clear()
        cfg = {"BACKUP_DIR": self.URL, "BACKUP_EVERY_HOURS": "12", "BACKUP_START_HOUR": "1", **conf}
        self.assertEqual(bk.cmd_run(mock.Mock(prune=False, due=True), cfg, run=self.run, now=now), 0)
        return "backup" in self.run.verbs()

    def test_only_at_the_chosen_hours_and_missed_ones_are_made_up_for(self):
        self.remote()
        bk.save({"last_ok": self.at(2, 1), "repo": self.URL, "error": ""})
        self.assertEqual([h for h in range(2, 24) if self.ran(self.at(2, h))], [13])
        self.assertTrue(self.ran(self.at(3, 9)))      # off at 01:00: made up for at the first look, then back to the hours
        self.assertFalse(self.ran(self.at(3, 10)))
        self.assertTrue(self.ran(self.at(3, 13)))
        self.assertTrue(self.ran(self.at(3, 14), BACKUP_EVERY_HOURS="1"))

    def test_a_failed_one_and_a_new_place_do_not_wait(self):
        self.remote()
        now = self.at(2, 14)
        for st in ({"error": "drive full"}, {"sent_to": ""}, {"last_ok": 0}):
            bk.save({"last_ok": now - 1800, "repo": self.URL, "error": "", **st})
            self.assertTrue(self.ran(now), st)

    def test_alerts_go_by_the_chosen_hours(self):
        now = self.at(5, 12)

        def said(every, hours_ago, error="x"):
            st = {"last_ok": now - hours_ago * 3600, "last_try": now, "error": error, "repo": self.URL}
            with mock.patch.object(health.sb, "read_json", return_value=st):
                return [t for _l, t in health.backup_problems({"BACKUP_DIR": self.URL, "BACKUP_EVERY_HOURS": every}, now)]
        self.assertEqual((said("12", 13), said("24", 25), said("12", 23, "")), ([], [], []))
        self.assertIn("over 14 hours", said("12", 15)[0])
        self.assertIn("over 3 hours", said("1", 4)[0])
        for every, ago, limit in (("12", 25, 24), ("24", 49, 48)):
            text = said(every, ago)[0]
            self.assertIn(f"no backup for over {limit} hours", text)
            self.assertTrue(sb.EMERGENCY_RE.search(text))

    def test_choosing(self):
        self.conf(BACKUP_DIR=self.URL)
        self.assertIn("every 12 hours (01:00, 13:00)", auto.set_every(bk, 12, 1, "ada"))
        self.assertIn("once a day (01:00)", auto.set_every(bk, 24, None, "ada"))    # the start hour stays
        before = rd(sb.CONF_PATH)
        for hours, at in ((5, None), (0, None), ("12", None), (True, None), (12, 24), (12, -1)):
            with self.assertRaises(ValueError):
                auto.set_every(bk, hours, at, "ada")
        self.assertEqual(rd(sb.CONF_PATH), before)
        self.assertEqual([sb.backup_every({"BACKUP_EVERY_HOURS": v}) for v in ("", "5", "x", "-12", "12")], [1, 1, 1, 1, 12])

    def test_choosing_what_is_kept(self):
        self.conf(BACKUP_DIR=self.URL)
        self.assertIn("can't be brought back", auto.set_keep(bk, "newest", "ada"))
        self.assertTrue(bk.keeps_newest())
        with self.assertRaises(ValueError):
            auto.set_keep(bk, "one", "ada")
        auto.set_keep(bk, "history", "ada")
        self.assertFalse(bk.keeps_newest())

    def test_a_drive_here_is_still_cleaned_up_daily(self):
        # 05:00, when old snapshots are forgotten, isn't one of the hours
        with mock.patch.object(bk, "restic_env", return_value={}), mock.patch.object(bk, "make_pass_file"), \
                mock.patch.object(bk, "PASS_FILE", sb.CONF_PATH), mock.patch.object(bk, "same_drive_as_system", return_value=False):
            repo = tempfile.mkdtemp(dir=self.d)
            open(os.path.join(repo, "config"), "w").close()
            got = []
            for day, hour in ((2, 1), (2, 13), (3, 1), (3, 13)):
                self.assertTrue(self.ran(self.at(day, hour), BACKUP_DIR=repo))
                got.append("forget" in self.run.verbs())
        self.assertEqual(got, [True, False, True, False])


if __name__ == "__main__":
    unittest.main()
