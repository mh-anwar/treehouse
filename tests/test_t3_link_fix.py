"""T3 links that keep failing go to the crash-fixing agent (lib/sblinkfix.py, sharedbox-janitor link_pass,
sbcrash.plan): one incident per pair of machines and kind of error, filed once, gone when the links work again.
    python3 -m unittest tests.test_t3_link_fix -v"""

import importlib.machinery
import importlib.util
import os
import pwd
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
sys.path.insert(0, LIB)
sys.path.insert(0, os.path.join(ROOT, "tests"))
import sbtestenv  # noqa: F401,E402
import sbcrash  # noqa: E402
import sbfed  # noqa: E402
import sblinkfix as lf  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


NOW = 1_800_000_000
NAMES = ["birchbox", "oakbox", "elmbox"]
DUP = "{url} answers as elmbox, which is already linked at another address. If elmbox moved, forget t"


def failing(url, tries, why, start=NOW - 2 * 86400):
    """A t3-links.json record after `tries` failed tries, the way the link pass writes it."""
    mem = sbfed.link_ok(url, 0, "")
    for i in range(tries):
        mem = sbfed.link_failed(mem, url, start + i * 86400, why.format(url=url), "",
                                here={"state": "running", "version": "0.1.16", "id": "0" * 8 + "-1111-2222-3333-"
                                      + "4" * 12}, there={"state": "asleep", "version": "0.1.15"})
    return mem


class Grouping(unittest.TestCase):
    def test_one_cause_on_both_sides_is_one_incident(self):
        a_url, b_url = "http://oakbox.tail0.ts.net:20000", "http://oakbox.tail0.ts.net:20100"
        birch = lf.gather({"ada": {"links": {"oakbox": failing(a_url, 2, DUP)}},
                           "rowan": {"links": {"oakbox": failing(b_url, 3, DUP)}},
                           "jo42": {"links": {"oakbox": failing(b_url, 1, DUP, start=NOW - 600)}}},  # not yet
                          "birchbox", NAMES, NOW)
        oak = lf.gather({"ada": {"links": {"birchbox": failing("http://birchbox.tail0.ts.net:20000", 2, DUP)}}},
                        "oakbox", NAMES, NOW)
        self.assertEqual(len(birch), 1)
        (k, inc), = birch.items()
        self.assertEqual([r["account"] for r in inc["accounts"]], ["ada", "rowan"])
        self.assertEqual(list(oak), [k])  # the other side's view combines into the same incident
        other = lf.gather({"ada": {"links": {"oakbox": failing(a_url, 2, "no pairing code: no answer")}}},
                          "birchbox", NAMES, NOW)
        self.assertNotEqual(list(other), [k])  # a different error is a new incident
        text = lf.incident_text(k, inc, "birchbox", "abc", sbcrash.REPO, sbcrash.render)
        fm, secs = sbcrash.parse(text)
        self.assertEqual((fm["mode"], fm["count"], fm["dedupe_key"]), ("link", "2", k))
        self.assertIn("0.1.15", secs["Context"])  # the other side's T3 version
        self.assertIn(a_url, secs["Log tail"])


class Pass(unittest.TestCase):
    """Root's tick files it once and removes it on recovery; the plan sends it once; the friend sees the state."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="sblinkfix-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.janitor = load("janitor_linkfix", os.path.join(LIB, "sharedbox-janitor"))
        me = pwd.getpwuid(os.getuid())
        self.home = os.path.join(self.tmp, "ada")
        os.makedirs(os.path.join(self.home, ".sharedbox"))
        self.owner_home = os.path.join(self.tmp, "owner")
        owner = pwd.struct_passwd(("owner", "x", os.getuid(), os.getgid(), "", self.owner_home, "/bin/sh"))
        self.users = {"ada": {"uid": me.pw_uid, "home": self.home, "status": "active"}}
        self.inc_dir = os.path.join(self.tmp, "incidents")
        sb = self.janitor.sb
        patches = [(sbcrash, "INCIDENTS", self.inc_dir), (lf, "STATUS", os.path.join(self.tmp, "status.json")),
                   (sb, "boxes", lambda cfg: {n: f"100.64.0.{i + 1}" for i, n in enumerate(NAMES)}),
                   (sb, "tailscale_ip4", lambda: "100.64.0.1"), (sb, "owner_account", lambda cfg: owner),
                   (sb, "T3_STATE", os.path.join(self.tmp, "t3.json")), (sbcrash, "host_name", lambda: "birchbox")]
        for obj, name, new in patches:
            old = getattr(obj, name)
            setattr(obj, name, new)
            self.addCleanup(setattr, obj, name, old)

    def links(self, recs):
        sbfed.write_private(os.path.join(self.home, ".sharedbox", "t3-links.json"), __import__("json").dumps(recs))

    def test_filed_once_until_it_recovers(self):
        url = "http://oakbox.tail0.ts.net:20000"
        self.links({"oakbox": failing(url, 2, DUP)})
        self.janitor.link_pass({}, self.users, NOW)
        (k,) = os.listdir(self.inc_dir)
        p = os.path.join(self.inc_dir, k, "incident.md")
        os.utime(p, (NOW - 100, NOW - 100))
        self.janitor.link_pass({}, self.users, NOW + 600)
        self.assertEqual(os.path.getmtime(p), NOW - 100)  # unchanged: not rewritten, so not "seen again"
        with open(p) as f:
            fm = dict(sbcrash.parse(f.read())[0], last_seen_ts=NOW)
        sent = {"runs": [{"key": k, "ts": NOW}]}
        crashes = {"runs": [{"key": c * 16, "ts": NOW - 60} for c in "abc"]}  # the crash fixes' day is used up
        self.assertEqual(sbcrash.plan({k: fm}, crashes, NOW), k)
        links = {"runs": [{"key": c * 16, "ts": NOW - 60, "mode": "link"} for c in "abc"]}
        self.assertIsNone(sbcrash.plan({k: fm}, links, NOW))  # links have their own day
        self.assertIsNone(sbcrash.plan({k: dict(fm, last_seen_ts=NOW + 9 * 86400)}, sent, NOW + 9 * 86400))
        # the fixing machine's word comes back; the friend's view finds it by the same key
        os.makedirs(os.path.dirname(os.path.join(self.owner_home, lf.AGENT_REL)))
        sbfed.write_private(os.path.join(self.owner_home, lf.AGENT_REL),
                            '{"%s": {"sent": %d, "result": "Fixed: both are linked again."}}' % (k, NOW))
        self.janitor.link_pass({}, self.users, NOW + 1200)
        view = lf.own_view({"oakbox": failing(url, 2, DUP)}, "birchbox", NAMES,
                           self.janitor.sb.read_json(lf.STATUS), NOW + 1200)
        self.assertIn("An agent looked at it: Fixed", lf.line("oakbox", view["oakbox"], lambda ts: "2d ago"))
        self.links({"oakbox": sbfed.link_ok(url, NOW + 30 * 86400, "")})  # it works again
        self.janitor.link_pass({}, self.users, NOW + 1800)
        self.assertEqual(os.listdir(self.inc_dir), [])
        self.assertEqual(self.janitor.sb.read_json(lf.STATUS), {})


class Fixer(unittest.TestCase):
    def test_copies_go_only_from_machines_that_answered(self):
        box = load("box_linkfix", os.path.join(LIB, "box"))
        tmp = tempfile.mkdtemp(prefix="sblinkfix-home-")
        self.addCleanup(shutil.rmtree, tmp, True)
        old = box.crash_home
        box.crash_home = lambda: tmp
        self.addCleanup(setattr, box, "crash_home", old)
        url = "http://oakbox.tail0.ts.net:20000"
        k, inc = next(iter(lf.gather({"ada": {"links": {"oakbox": failing(url, 2, DUP)}}}, "birchbox", NAMES,
                                     NOW).items()))
        for host in ("birchbox", "oakbox"):
            box.crash_store(lf.incident_text(k, inc, host, "abc", sbcrash.REPO, sbcrash.render))
        state = {"runs": [{"key": k, "ts": NOW}]}
        self.assertFalse(box.crash_links_gone({"birchbox": set()}, state))  # oakbox didn't answer: kept
        self.assertEqual(os.listdir(os.path.join(tmp, k, "hosts")), ["oakbox.md"])
        gone = {"birchbox": set(), "oakbox": {"ffffffffffffffff"}}
        self.assertFalse(box.crash_links_gone(gone, state, NOW + 60))  # fixed at once: the agent is still writing
        with open(os.path.join(tmp, k, "report.md"), "w") as f:
            f.write("## Verdict\nFixed.\n")
        self.assertTrue(box.crash_links_gone(gone, state, NOW + 120))
        self.assertEqual((os.listdir(tmp), state["runs"]), (["resolved"], []))  # sent again if it comes back
        self.assertTrue(os.path.exists(os.path.join(tmp, "resolved", k, "report.md")))  # the report is kept


if __name__ == "__main__":
    unittest.main()
