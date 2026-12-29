"""AI subscriptions across machines (Claude, ChatGPT, Google): a sign-in is copied only between machines in the same
group for that provider, and `box login KEY --share-with` moves a machine between groups. Other machines are faked
(no SSH).
    python3 -m unittest tests.test_account_groups -v"""

import argparse
import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbmulti  # noqa: E402

TMP = tempfile.mkdtemp(prefix="sbaccounts-")
_home, os.environ["HOME"] = os.environ.get("HOME"), TMP
box = sbtestenv.load_box()
if _home is not None:
    os.environ["HOME"] = _home

TOK = "sk-ant-oat01-" + "a" * 40
OLD = "sk-ant-oat01-" + "b" * 40


def codex(rt, refreshed):
    def token(**claims):
        return "test." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode() + ".fixture"
    issued = box._codex_refresh(json.dumps({"last_refresh": refreshed})) or 0
    return json.dumps({"auth_mode": "chatgpt", "OPENAI_API_KEY": None, "last_refresh": refreshed,
                       "tokens": {"id_token": token(sub="member"), "access_token": token(iat=issued, exp=issued + 864000),
                                  "refresh_token": rt, "account_id": "acc"}})


class Fleet:
    """Other machines as box sees them over SSH: {name: {key: {"group", "age", "text"}}}; old=True: an older treehouse
    that only knows Claude ("own")."""

    def __init__(self, **machines):
        self.m = machines
        self.calls = []

    def __call__(self, peer, cmd, input_text=None, timeout=120):
        self.calls.append((peer, cmd))
        p = self.m[peer]
        parts = cmd.split()
        act = parts[2]
        if act == "accounts-info":
            if p.get("old"):
                return {"ok": False, "error": "unknown action"}
            out = {k: {"group": v["group"], "age": v["age"], "sure": True} for k, v in p.items() if k != "old"}
            if "codex" in out:
                text = p["codex"]["text"] or ""
                out["codex"].update(issued=box._codex_times(text)[0], who=box._who("codex", text), stale=p["codex"]["age"] == 1)
            return {"ok": True, "accounts": out}
        if act == "claude-token-info":
            c = p["claude"]
            return {"ok": True, "mtime": c["age"], "own": bool(c["group"])}
        if act in ("account-put", "claude-token-put"):
            req = json.loads(input_text)
            k = req.get("key", "claude")
            v = p[k]
            age = req.get("age", req.get("mtime"))
            mine = v["group"] if not p.get("old") else ("x" if v["group"] else "")
            if mine != req.get("group", "") or age <= v["age"]:
                return {"ok": True, "kept": True}
            v.update(text=req.get("text", req.get("token")), age=age)
            return {"ok": True}
        if act == "account-group-set":
            v = p[parts[3]]
            g = "" if parts[4] == "-" else parts[4]
            if g != v["group"]:
                v.update(group=g, age=min(v["age"], 1))
            return {"ok": True}
        if act == "account-push":
            k, label = parts[3], box.ACCOUNT_LABELS[parts[3]]
            for q, other in self.m.items():
                o = other.get(k)
                if q != peer and o and o["group"] == p[k]["group"] and o["age"] < p[k]["age"]:
                    o.update(text=p[k]["text"], age=p[k]["age"])
            here = box.account_group(k) == p[k]["group"] and box.account_age(k) < p[k]["age"]
            return {"ok": True, "notes": [f"{label} sign-in copied to birchbox"] if here else []}
        return {"ok": False, "error": "unknown action"}


def acct(group="", age=0, text=None):
    return {"group": group, "age": age, "text": text}


class AccountGroups(unittest.TestCase):
    def setUp(self):
        for f in (*box.ACCOUNT_FILES.values(), box.ACCOUNTS_CONF, box.CLAUDE_OWN, box.FED_STATE, box.CODEX_NOTES, box.CODEX_DUE):
            if os.path.exists(f):
                os.unlink(f)
        # renewing is tests/test_codex_renew.py: here no Codex starts and this account's units stay as they are
        for p in (mock.patch.object(box, "me_box", return_value="birchbox"), mock.patch.object(box, "fed_nudge"),
                  mock.patch.object(box, "codex_watch"), mock.patch.object(box, "sctl")):
            p.start()
            self.addCleanup(p.stop)

    def fleet(self, **machines):
        f = Fleet(**machines)
        for p in (mock.patch.object(box, "fed_send_json", f),
                  mock.patch.object(box, "fed_peers", return_value={m: "" for m in machines}),
                  mock.patch.object(box, "portal_logged_in", return_value=True)):
            p.start()
            self.addCleanup(p.stop)
        return f

    def write(self, key, text, age):
        box.account_write(key, text, age)

    def test_peer_rejection_beats_timestamp_and_is_reported_without_tool_output(self):
        with mock.patch.object(box, "fed_peers", return_value={"oakbox": ""}), \
                mock.patch.object(box, "peer_accounts", return_value={"codex": {"age": 100, "state": "rejected"}}), \
                mock.patch.object(box, "fed_send_json", return_value={"state": "rejected", "error": "private"}), \
                mock.patch.object(box, "fed_peer_note") as note:
            self.assertFalse(box.account_groups("codex")["oakbox"]["signed_in"])
            row = box.portal_peer_login("codex", check=True, box="oakbox")["boxes"][0]
            self.assertNotIn("private", str(row))
            self.assertIn("box login codex --on oakbox", row["error"])
            note.assert_called_once_with("oakbox", "codex", False)

    def test_new_machine_shares_all_three_without_a_setup_step(self):
        self.write("codex", codex("rt-1", "2026-01-01T00:00:00Z"), 1000)
        self.write("claude", TOK, 2000)
        self.write("antigravity", json.dumps({"token": {"refresh_token": "google"}}), 2000)
        f = self.fleet(oakbox={k: acct() for k in box.ACCOUNT_FILES})
        box.account_push(["oakbox"])
        for key in box.ACCOUNT_FILES:
            self.assertEqual(box.account_group(key), "")
            self.assertEqual(f.m["oakbox"][key]["text"], box.account_read(key))

    def test_upgrade_keeps_legacy_and_explicit_groups_and_rejects_unreadable_choices(self):
        os.makedirs(os.path.dirname(box.ACCOUNTS_CONF), exist_ok=True)
        open(box.CLAUDE_OWN, "w").close()
        box.sb.write_json(box.ACCOUNTS_CONF, {"groups": {"codex": "work"}})
        self.assertEqual(box.account_group("claude"), "birchbox")
        self.assertEqual(box.account_group("codex"), "work")
        self.assertEqual(box.account_group("antigravity"), "")
        with open(box.ACCOUNTS_CONF, "w") as f:
            f.write("{")
        self.assertTrue(all(box.account_group(k) for k in box.ACCOUNT_FILES))

    def test_upgrade_keeps_distinct_accounts_and_accepts_newer_rotations(self):
        old = codex("rt-1", "2026-01-01T00:00:00Z")
        self.write("codex", old, 2000)
        age = box.account_age("codex")
        new = codex("rt-2", "2026-01-01T03:00:00+02:00")
        req = {"key": "codex", "age": age + 3600, "group": "", "text": new}
        self.assertTrue(box.account_put(dict(req, text=new.replace('"acc"', '"other"')))["kept"])
        self.assertEqual(box.account_read("codex"), old)
        with mock.patch.object(box, "_jwt_claims", return_value={}):
            self.assertTrue(box.account_put(req)["different_account"])
        self.assertEqual(box.account_put(req), {"ok": True})
        self.assertEqual(box.account_age("codex"), age + 3600)
        self.assertTrue(box.account_put(dict(req, text=old, age=age))["kept"])
        self.assertTrue(box.account_put(dict(req, text=old, age=age + 7200))["kept"])
        self.assertEqual(box.account_read("codex"), new)

    def test_rotation_during_inbound_copy_wins_without_leaving_an_extra_file(self):
        self.write("codex", codex("rt-1", "2026-01-01T00:00:00Z"), 1000)
        expected = box.file_version(box.CODEX_AUTH)
        new = codex("rt-3", "2026-01-03T00:00:00Z")
        self.write("codex", new, 3000)
        folder = os.path.dirname(box.CODEX_AUTH)
        before = os.listdir(folder)
        self.assertFalse(box.account_write("codex", codex("rt-2", "2026-01-02T00:00:00Z"), 2000, expected))
        self.assertEqual(box.account_read("codex"), new)
        self.assertEqual(os.listdir(folder), before)

    def test_upgrade_keeps_machines_together_that_shared_this_ones_sign_in(self):
        """`--share-with birchbox` was stored only on the machine that joined; birchbox itself never chose anything."""
        for seen in (True, False):             # its group is remembered here (a friend), or only it knows (the owner account)
            with self.subTest(seen=seen):
                self.setUp()
                self.write("codex", codex("rt-2", "2026-12-10T00:00:00Z"), 6)
                f = self.fleet(ashbox={"codex": acct()}, oakbox={"codex": acct("birchbox", 1000, codex("rt-1", "2026-12-01T00:00:00Z"))})
                os.makedirs(os.path.dirname(box.FED_STATE), exist_ok=True)
                box.sb.write_json(box.FED_STATE, {"peers": {m: dict({"ssh": True}, **({"account_groups": {"codex": f.m[m]["codex"]["group"]}} if seen else {}))
                                                            for m in f.m}})
                with mock.patch.object(box.sb, "boxes", return_value=dict.fromkeys(("birchbox", *f.m), "")):
                    box.account_tick()
                self.assertIn("rt-2", f.m["oakbox"]["codex"]["text"])
                self.assertIsNone(f.m["ashbox"]["codex"]["text"])        # never part of it
                os.unlink(box.FED_STATE)
                self.assertEqual(box.account_group("codex"), "birchbox")     # written down
        self.setUp()
        new = codex("rt-3", "2026-12-11T00:00:00Z")          # and the other way round: that machine renewed it first
        self.write("codex", codex("rt-2", "2026-12-10T00:00:00Z"), 6)
        box.account_put({"key": "codex", "group": "birchbox", "age": box._codex_refresh(new), "text": new})
        self.assertEqual(box.account_read("codex"), new)

    def test_a_renewed_sign_in_reaches_machines_whose_group_isnt_remembered(self):
        self.write("codex", codex("rt-2", "2026-12-10T00:00:00Z"), 6)
        f = self.fleet(oakbox={"codex": acct()})
        os.makedirs(os.path.dirname(box.FED_STATE), exist_ok=True)
        box.sb.write_json(box.FED_STATE, {"peers": {"oakbox": {"ssh": True}}})
        with mock.patch.object(box.sb, "boxes", return_value={"birchbox": "", "oakbox": ""}):
            box.account_tick()
        self.assertIn("rt-2", f.m["oakbox"]["codex"]["text"])

    def test_no_stale_or_rotated_credential_sent_after_ssh_lookup(self):
        self.write("codex", codex("rt-1", "2026-01-01T00:00:00Z"), 1000)
        def rotate(peer, timeout):
            self.write("codex", codex("rt-2", "2026-01-02T00:00:00Z"), 2000)
            return {"codex": acct()}
        with mock.patch.object(box, "peer_accounts", side_effect=rotate), mock.patch.object(box, "fed_send_json") as send:
            box.account_push(["oakbox"])
            send.assert_not_called()
        box.set_account_group("codex", "work")
        f = self.fleet(oakbox={"codex": acct("work")})
        box.account_push(["oakbox"])
        self.assertIsNone(f.m["oakbox"]["codex"]["text"])

    def test_peer_login_does_not_change_groups_and_logout_blocks_copies(self):
        f = self.fleet(oakbox={"claude": acct()})
        box.portal_peer_login("claude", box="oakbox")
        self.assertEqual(f.calls, [("oakbox", "box _portal login-start claude")])
        for k in ("codex", "antigravity"):
            box.portal_logout(k)
            self.assertTrue(box.account_group(k))
            self.assertTrue(box.account_put({"key": k, "age": 1000, "group": "", "text": ""})["kept"])

    def test_claude_push_only_within_the_group(self):
        self.write("claude", TOK, 2000)
        f = self.fleet(oakbox={"claude": acct("", 1000, OLD)},          # shared, older: gets it
                       elmbox={"claude": acct("elmbox", 0)},            # its own: never
                       ashbox={"claude": acct("", 3000, OLD)},          # newer already: kept
                       yewbox={"claude": acct("yewbox", 0), "old": True})  # older treehouse with its own
        notes = []
        box.account_push(sorted(f.m), notes)
        self.assertEqual(f.m["oakbox"]["claude"]["text"], TOK)
        self.assertIsNone(f.m["elmbox"]["claude"]["text"])
        self.assertEqual(f.m["ashbox"]["claude"]["text"], OLD)
        self.assertIsNone(f.m["yewbox"]["claude"]["text"])
        self.assertEqual(notes, ["Claude sign-in copied to oakbox"])

    def test_chatgpt_two_machines_on_one_subscription_one_on_another(self):
        self.write("codex", codex("rt-1", "2026-12-01T00:00:00Z"), 5)
        f = self.fleet(oakbox={"codex": acct("oakbox", 0)},
                       elmbox={"codex": acct("elmbox", 1_800_000_000, codex("rt-e", "2027-01-15T00:00:00Z"))})
        # both peers explicitly use private accounts
        box.account_push(sorted(f.m))
        self.assertIsNone(f.m["oakbox"]["codex"]["text"])
        # oakbox uses the same subscription as this machine: our sign-in goes there at once
        os.makedirs(os.path.dirname(box.FED_STATE), exist_ok=True)
        box.sb.write_json(box.FED_STATE, {"peers": {"oakbox": {"ssh": True}, "elmbox": {"ssh": True}}})
        res = box.account_share("codex", "birchbox", "oakbox")
        self.assertTrue(res["ok"], res)
        self.assertEqual(f.m["oakbox"]["codex"]["group"], "")
        self.assertIn("rt-1", f.m["oakbox"]["codex"]["text"])
        self.assertNotIn("rt-1", f.m["elmbox"]["codex"]["text"])  # elmbox keeps its own
        # this machine refreshes (Codex rotated the refresh token): the tick copies the new one to oakbox
        self.write("codex", codex("rt-2", "2026-12-10T00:00:00Z"), 6)
        with mock.patch.object(box.sb, "boxes", return_value={"birchbox": "", "oakbox": "", "elmbox": ""}):
            box.account_tick()
        self.assertIn("rt-2", f.m["oakbox"]["codex"]["text"])
        # a sign-in from elmbox's subscription is refused here
        out = box.account_put({"key": "codex", "group": "elmbox", "age": 2_000_000_000, "text": codex("rt-e", "x")})
        self.assertTrue(out.get("kept"))

    def test_joining_a_group_takes_its_sign_in(self):
        self.write("antigravity", json.dumps({"token": {"refresh_token": "mine"}}), 2000)
        f = self.fleet(oakbox={"antigravity": acct("oakbox", 9000, json.dumps({"token": {"refresh_token": "oak"}}))})
        res = box.account_share("antigravity", "oakbox")
        self.assertTrue(res["ok"], res)
        self.assertEqual(box.account_group("antigravity"), "oakbox")
        self.assertEqual(box.account_age("antigravity"), 1)  # ours is now the oldest in that group
        self.assertIn(("oakbox", "box _portal account-push antigravity"), f.calls)
        self.assertIn("copied from oakbox", res["message"])
        # oakbox's push arrives: taken, and no longer marked stale
        self.assertEqual(box.account_put({"key": "antigravity", "group": "oakbox", "age": 9000,
                                          "text": json.dumps({"token": {"refresh_token": "oak"}})}), {"ok": True})
        self.assertEqual(box.account_age("antigravity"), 9000)

    def test_sign_out_leaves_the_group(self):
        self.write("claude", TOK, 2000)
        box.portal_logout("claude")
        g = box.account_group("claude")
        self.assertTrue(g.startswith("birchbox-"), g)
        self.assertTrue(os.path.exists(box.CLAUDE_OWN))  # older machines don't copy into it either

    def test_older_machine_asking_for_claude(self):
        self.write("claude", OLD, 1000)
        box.set_account_group("claude", "elmbox")

        def put(req):
            out = io.StringIO()
            with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(req))), redirect_stdout(out):
                box.cmd_portal(argparse.Namespace(action="claude-token-put", key=None, arg=None))
            return json.loads(out.getvalue())
        self.assertTrue(put({"token": TOK, "mtime": 9000})["kept"])  # no group = shared
        self.assertNotIn("kept", put({"token": TOK, "mtime": 9000, "group": "elmbox"}))
        self.assertEqual(box.fed_read(box.CLAUDE_TOKEN).strip(), TOK)


class RightMachine(unittest.TestCase):
    """A sign-in goes to the machine that was meant and to this person's account there, or nowhere (sbboxcore.fed_pinned)."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="sbpin-")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.hosts, self.accounts = os.path.join(self.d, "known_hosts"), os.path.join(self.d, "owner-accounts.json")
        with open(self.hosts, "w") as f:
            f.write("oakbox,100.64.0.2 ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl\n")
        self.owner = None
        for p in (mock.patch.object(box, "FED_HOSTS", self.hosts), mock.patch.object(box, "FED_ACCOUNTS", self.accounts),
                  mock.patch.object(box.sb, "boxes", lambda cfg: {"birchbox": "100.64.0.1", "oakbox": "100.64.0.2", "elmbox": "100.64.0.3"}),
                  mock.patch.object(box.sb, "owner_account", lambda cfg: self.owner)):
            p.start()
            self.addCleanup(p.stop)

    def goes_to(self, peer):
        """What ssh itself makes of it, with a config that sends every name somewhere else."""
        conf = os.path.join(self.d, "config")
        with open(conf, "w") as f:
            f.write("Host *\n  HostName 203.0.113.9\n  User mallory\n  ProxyJump 203.0.113.8\n  HostKeyAlias other\n  StrictHostKeyChecking no\n"
                    "  UserKnownHostsFile /dev/null\n  ControlMaster auto\n  ControlPath /tmp/shared-%r\n  ForwardAgent yes\n")
        out = subprocess.run(["ssh", "-F", conf, "-G", *box.fed_pinned(peer), *sbmulti.SSH_OPTS, peer], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        return dict(ln.split(" ", 1) for ln in out.stdout.splitlines() if " " in ln)

    def test_a_name_that_points_elsewhere_changes_nothing(self):
        got = self.goes_to("oakbox")
        want = {"hostname": "100.64.0.2", "user": box.ME.pw_name, "hostkeyalias": "oakbox", "userknownhostsfile": self.hosts,
                "forwardagent": "no", "controlmaster": "false"}
        self.assertEqual({k: got.get(k) for k in want}, want)
        self.assertIn(got["stricthostkeychecking"], ("true", "yes"))
        self.assertFalse({"proxyjump", "proxycommand", "controlpath"} & {k for k, v in got.items() if v != "none"})

    def test_the_owner_account_has_another_name_there(self):
        self.owner = box.ME
        self.assertIsNone(box.fed_pinned("oakbox"))            # not said yet: nothing is sent
        box.sb.write_json(self.accounts, {"oakbox": "ada", "elmbox": "-oProxyCommand=x"})
        self.assertEqual(self.goes_to("oakbox")["user"], "ada")
        self.assertIsNone(box.fed_pinned("elmbox"))

    def test_nothing_leaves_for_a_machine_that_isnt_known(self):
        with mock.patch.object(box.subprocess, "run") as run:
            for peer in ("elmbox", "stranger"):
                r = box.fed_send_json(peer, "box _portal account-put", "secret")
                self.assertFalse(r["ok"])
                self.assertIn("confirmed who it is", r["error"])
            os.unlink(self.hosts)
            self.assertFalse(box.fed_send_json("oakbox", "box _portal account-put", "secret")["ok"])
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
