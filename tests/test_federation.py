"""Tests for lib/sbfed.py (accounts across boxes). Pure logic plus a real ssh-keygen sign/verify round trip:
    python3 -m unittest tests.test_federation -v"""

import base64
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))
try:
    import sbtestenv  # noqa: F401,E402  (throwaway SHAREDBOX dirs; from the shared test helpers)
except ImportError:
    pass
import sbfed as f  # noqa: E402

NOW = 1_800_000_000


def fake_key(tag="a", kind="ssh-ed25519"):
    blob = len(kind).to_bytes(4, "big") + kind.encode() + (32).to_bytes(4, "big") + tag.encode().ljust(32, b"x")
    return f"{kind} {base64.b64encode(blob).decode()} {tag}@box"


def roster(box="birchbox", role="primary", users=None, serial=5, ts=NOW):
    return f.build_roster(box, role, users or {}, serial, ts)


def u(uid, status="active", keys=(), home=None, limits=None):
    d = {"uid": uid, "status": status, "keys": list(keys), "limits": limits or {}}
    if home:
        d["home"] = home
    return d


class Keys(unittest.TestCase):
    def test_plain_key_kept_and_comment_tidied(self):
        k = fake_key("dave")
        self.assertEqual(f.clean_key(k + " ;rm -rf"), k + "rm-rf")

    def test_options_and_garbage_refused(self):
        self.assertIsNone(f.clean_key('command="sh" ' + fake_key()))
        self.assertIsNone(f.clean_key("ssh-ed25519 !!!notbase64"))
        self.assertIsNone(f.clean_key(""))

    def test_type_must_match_blob(self):
        k = fake_key()
        self.assertIsNone(f.clean_key("ssh-rsa " + k.split()[1]))

    def test_managed_block_replaces_only_ours(self):
        user = "ssh-ed25519 AAAA mine\n"
        t1 = f.managed_block(user, ["k1"])
        self.assertTrue(t1.startswith(user) and "k1" in t1)
        t2 = f.managed_block(t1, ["k2"])
        self.assertNotIn("k1", t2)
        self.assertIn("k2", t2)
        self.assertEqual(t2.count(f.BEGIN), 1)
        self.assertEqual(f.managed_block(t2, []), user)

    def test_own_keys_skip_our_block(self):
        mine, peer = fake_key("laptop"), fake_key("peer")
        text = mine + "\n" + f.managed_block("", [peer])
        self.assertEqual(f.own_keys(text), [mine])


class Roster(unittest.TestCase):
    def test_build_drops_bad_names_and_keys_and_unknown_limits(self):
        d = roster(users={"dave": u(2000, keys=[fake_key(), "junk"], limits={"MEMORY_MAX": "9G", "X": "1"}),
                          "Bad Name": u(2001)})
        self.assertEqual(list(d["users"]), ["dave"])
        self.assertEqual(len(d["users"]["dave"]["keys"]), 1)
        self.assertEqual(d["users"]["dave"]["limits"], {"MEMORY_MAX": "9G"})
        self.assertEqual(d["users"]["dave"]["home"], "birchbox")

    def test_check_refuses_replay_wrong_box_and_future(self):
        d = roster(serial=10)
        self.assertEqual(f.check_roster(d, "birchbox", 9, NOW), (True, ""))
        self.assertTrue(f.check_roster(d, "birchbox", 10, NOW)[0])  # same one again: harmless
        self.assertFalse(f.check_roster(d, "birchbox", 11, NOW)[0])
        self.assertFalse(f.check_roster(d, "oakbox", 0, NOW)[0])
        self.assertFalse(f.check_roster(roster(ts=NOW + 3600), "birchbox", 0, NOW)[0])

    def test_stale_roster_is_not_fresh(self):
        self.assertTrue(f.fresh(roster(), NOW + 3600))
        self.assertFalse(f.fresh(roster(), NOW + f.MAX_AGE + 1))


class PlanAccounts(unittest.TestCase):
    def plan(self, users, local=None, passwd=None):
        return f.plan_accounts(roster(users=users), local or {}, passwd or {}, 2000, 2999)

    def test_new_active_user_is_created_with_same_uid(self):
        self.assertEqual(self.plan({"dave": u(2000)}), [("create", "dave", 2000)])

    def test_suspended_upstream_and_absent_here_is_not_created(self):
        self.assertEqual(self.plan({"dave": u(2000, "suspended")}), [])

    def test_uid_conflicts_are_reported_never_forced(self):
        self.assertEqual(self.plan({"dave": u(2000)}, passwd={"rowan": 2000})[0][0], "conflict")
        self.assertEqual(self.plan({"dave": u(2000)}, passwd={"gid:2000": "docker"})[0][0], "conflict")
        self.assertEqual(self.plan({"dave": u(2000)}, passwd={"dave": 1000})[0][0], "conflict")
        self.assertEqual(self.plan({"dave": u(500)})[0][0], "conflict")

    def test_local_account_not_a_mirror_is_left_alone(self):
        p = self.plan({"dave": u(2000, "suspended")}, local={"dave": {"uid": 2000, "status": "active"}})
        self.assertEqual(p[0][0], "conflict")

    def test_suspend_resume_follow_upstream(self):
        local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox"}}
        self.assertEqual(self.plan({"dave": u(2000, "suspended")}, local)[0][:2], ("suspend", "dave"))
        local["dave"]["status"] = "suspended"
        self.assertEqual(self.plan({"dave": u(2000)}, local)[0][:2], ("resume", "dave"))

    def test_removed_upstream_is_suspended_not_deleted(self):
        local = {"kai": {"uid": 2001, "status": "active", "home_box": "birchbox"}}
        p = self.plan({}, local)
        self.assertEqual(p, [("suspend", "kai", "removed on birchbox (home kept here)")])
        self.assertFalse(any(a in ("delete", "remove") for a, _, _ in p))

    def test_limits_follow_upstream(self):
        local = {"dave": {"uid": 2000, "status": "active", "home_box": "birchbox", "limits": {}}}
        self.assertEqual(self.plan({"dave": u(2000, limits={"MEMORY_MAX": "9G"})}, local),
                         [("limits", "dave", {"MEMORY_MAX": "9G"})])

    def test_users_homed_elsewhere_are_ignored(self):
        self.assertEqual(self.plan({"dave": u(2000, home="oakbox")}), [])


class MergeKeys(unittest.TestCase):
    def test_only_same_uid_active_and_recent(self):
        k1, k2, k3 = fake_key("1"), fake_key("2"), fake_key("3")
        docs = {"a": roster("a", users={"dave": u(2000, keys=[k1]), "kai": u(2001, keys=[k2])}),
                "b": roster("b", users={"dave": u(2000, keys=[k1, k3])}),
                "old": roster("old", users={"dave": u(2000, keys=[fake_key("4")])}, ts=NOW - 30 * 86400)}
        out = f.merge_keys({"dave": 2000, "kai": 9999}, docs, NOW)
        self.assertEqual(out["dave"], [k1, k3])
        self.assertEqual(out["kai"], [])

    def test_present_on(self):
        docs = {"a": roster("a", users={"dave": u(2000)}), "b": roster("b", users={"dave": u(2000, "suspended")})}
        self.assertEqual(f.present_on(docs, "dave", 2000, NOW), ["a"])


class SshAndT3(unittest.TestCase):
    def test_ssh_config_skips_self(self):
        lines = f.ssh_config_lines({"birchbox": "100.64.0.11", "oakbox": "100.64.0.12"},
                                   "birchbox", "dave")
        self.assertIn("Host oakbox", lines)
        self.assertIn("  User dave", lines)
        self.assertNotIn("Host birchbox", lines)

    def test_known_hosts_from_rosters(self):
        d = f.build_roster("oakbox", "secondary", {}, 1, NOW, host_key=fake_key("host"))
        self.assertEqual(f.known_hosts_lines({"oakbox": "100.64.0.12"}, {"oakbox": d}),
                         ["oakbox,100.64.0.12 " + f.key_id(fake_key("host"))])

    def test_the_owners_keys_are_only_fingerprints(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, ".ssh"))
            for name, text in (("id_ed25519.pub", fake_key("own")), ("id_junk.pub", "hello"), ("other.pub", fake_key("other"))):
                with open(os.path.join(d, ".ssh", name), "w") as fh:
                    fh.write(text + "\n")
            os.mkfifo(os.path.join(d, ".ssh", "id_pipe.pub"))
            got = f.account_key_prints(d)
        self.assertEqual(got, [f.key_print(f.key_id(fake_key("own")) + " another label")])
        doc = f.build_roster("oakbox", "secondary", {}, 1, NOW, owner_keys=got + ["junk", 1])
        self.assertEqual(doc["owner_keys"], got)
        self.assertNotIn(fake_key("own").split()[1], f.encode(doc).decode())

    def test_pair_token(self):
        self.assertEqual(f.pair_token("http://1.2.3.4:20000/pair#token=ABC123"), "ABC123")
        self.assertEqual(f.pair_token("http://1.2.3.4:20000/pair?token=XYZ"), "XYZ")
        self.assertEqual(f.pair_token("http://x/"), "")

    def test_link_due(self):
        url = "http://100.64.0.12:20000"
        later = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW + 20 * 86400))
        soon = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(NOW + 2 * 86400))
        self.assertFalse(f.link_due([{"urls": [url + "/"], "expiresAt": later}], url, NOW))
        self.assertTrue(f.link_due([{"urls": [url], "expiresAt": soon}], url, NOW))
        self.assertTrue(f.link_due([{"urls": ["http://other"], "expiresAt": later}], url, NOW))
        self.assertTrue(f.link_due([], url, NOW))
        for why in ("The linked environment no longer accepts this link. It may have been revoked there; link it again.",
                    "The link to oakbox lost its credential. Link it again."):
            self.assertTrue(f.link_due([{"urls": [url], "expiresAt": later, "lastError": why}], url, NOW), why)
        self.assertFalse(f.link_due([{"urls": [url], "expiresAt": later, "lastError": "timed out"}], url, NOW))

    def test_link_pass_spares_sleeping_t3_and_backs_off(self):
        url = "http://100.64.0.12:20000"
        a, b = "00000000-1111-2222-3333-444444444444", "ffffffff-1111-2222-3333-444444444444"
        good = f.link_ok(url, NOW + 20 * 86400, a)
        self.assertEqual(f.link_skip(good, url, NOW, True, a), "linked")  # asleep, link good for weeks: no T3 call
        self.assertEqual(f.link_skip(good, url, NOW, False, a), "")       # awake: asking T3 costs nothing
        self.assertEqual(f.link_skip(good, url, NOW + 15 * 86400, True, a), "")  # due within RELINK_DAYS
        self.assertEqual(f.link_skip({}, url, NOW, True, a), "")          # nothing remembered yet
        mem, waits = good, []
        for _ in range(4):
            mem = f.link_failed(mem, url, NOW, "That address is this environment.", a)
            waits.append(mem["next_try"] - NOW)
        self.assertEqual(waits, [86400, 86400, 7 * 86400, 7 * 86400])
        self.assertEqual(f.link_skip(mem, url, NOW + 3600, True, a), "retry later")
        self.assertEqual(f.link_skip(mem, url, NOW + 3600, False, a), "retry later")  # awake: still wakes the other
        self.assertEqual(f.link_skip(mem, url, NOW + 8 * 86400, True, a), "")
        self.assertEqual(f.link_skip(mem, url, NOW + 3600, True, b), "")  # it has a new identity: try now
        self.assertEqual(f.link_skip(mem, url, NOW + 3600, True, a, force=True), "")
        self.assertTrue(f.renews_t3_id("oakbox", "birchbox"))
        self.assertFalse(f.renews_t3_id("birchbox", "oakbox"))

    def test_link_argv(self):
        self.assertEqual(f.link_argv("http://h:1", "T")[:5], ["t3", "environment", "link", "http://h:1",
                                                              "--pairing-code"])

    def test_role_defaults_to_primary(self):
        self.assertEqual(f.role({}), "primary")
        self.assertEqual(f.role({"BOX_ROLE": "Secondary"}), "secondary")


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
class Signing(unittest.TestCase):
    def test_sign_verify_round_trip_and_tamper(self):
        d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, d, True)
        key = os.path.join(d, "k")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", key], check=True)
        signers = os.path.join(d, "allowed")
        with open(key + ".pub") as pub, open(signers, "w") as fh:
            fh.write(f.signer_line("birchbox", pub.read()) + "\n")
        w = f.wire(roster(users={"dave": u(2000)}), key)
        doc, why = f.unwire(w, signers, "birchbox")
        self.assertEqual((doc or {}).get("users", {}).get("dave", {}).get("uid"), 2000, why)
        self.assertIsNone(f.unwire(w, signers, "oakbox")[0])  # signed by another box's identity
        bad = dict(w, doc=w["doc"].replace("2000", "2999"))
        self.assertIsNone(f.unwire(bad, signers, "birchbox")[0])



class LinkExpiryUTC(unittest.TestCase):
    def test_utc_whatever_the_local_daylight_saving(self):
        import calendar
        old = os.environ.get("TZ")
        os.environ["TZ"] = "America/Toronto"
        time.tzset()
        try:
            envs = [{"urls": ["http://100.64.0.2:3773/"], "expiresAt": "2026-07-01T12:00:00.000Z"}]
            self.assertEqual(f.link_expiry(envs, "http://100.64.0.2:3773"),
                             calendar.timegm((2026, 7, 1, 12, 0, 0, 0, 0, 0)))
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class SessionScan(unittest.TestCase):
    def test_a_big_claude_history_doesnt_hide_codex(self):
        import sbwhere
        home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, home, True)
        for i in range(30):
            p = os.path.join(home, ".claude", "projects", f"p{i}")
            os.makedirs(p)
            open(os.path.join(p, "s.jsonl"), "w").close()
            os.utime(os.path.join(p, "s.jsonl"), (1000, 1000))
        c = os.path.join(home, ".codex", "sessions", "2026")
        os.makedirs(c)
        open(os.path.join(c, "r.jsonl"), "w").close()
        os.utime(os.path.join(c, "r.jsonl"), (5000, 5000))
        self.assertEqual(sbwhere.newest_session_change(home, budget=20), 5000)

if __name__ == "__main__":
    unittest.main()
