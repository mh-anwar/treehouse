"""lib/sbvulns.py: what's installed (npm incl. pnpm's store, global npm tools, Python), matched against OSV and
CISA's exploited list with the network faked; the health alert and `box vulns` built from its file."""

import importlib.machinery
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbcommon as sb  # noqa: E402
import sbvulns  # noqa: E402


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, path)
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    old, sys.argv = sys.argv, [name]
    try:
        loader.exec_module(mod)
    finally:
        sys.argv = old
    return mod


def pkg(d, name, version):
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "package.json"), "w") as f:
        json.dump({"name": name, "version": version}, f)


class Fake:
    """OSV and CISA, answering from dicts: batch = {(eco, name, ver): [ids]}, vulns = {id: record}."""

    def __init__(self, batch=None, vulns=None, kev=()):
        self.batch, self.vulns, self.kev, self.calls = batch or {}, vulns or {}, list(kev), []

    def __call__(self, url, body=None):
        self.calls.append(url)
        if url == sbvulns.OSV_BATCH:
            res = []
            for q in body["queries"]:
                k = (q["package"]["ecosystem"], q["package"]["name"], q["version"])
                res.append({"vulns": [{"id": i, "modified": "m1"} for i in self.batch.get(k, [])]})
            return {"results": res}
        if url.startswith(sbvulns.OSV_VULN):
            return dict(self.vulns[url[len(sbvulns.OSV_VULN):]], modified="m1")
        if url == sbvulns.KEV_URL:
            return {"catalogVersion": "2099.01.01", "vulnerabilities": self.kev}
        raise AssertionError(url)


class Inventory(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)

    def test_npm_tree_reads_pnpm_store_scopes_and_nesting_but_not_fixtures(self):
        nm = os.path.join(self.d, "node_modules")
        pkg(os.path.join(nm, ".pnpm", "vite@8.2.1", "node_modules", "vite"), "vite", "8.2.1")
        pkg(os.path.join(nm, ".pnpm", "vite@8.2.1", "node_modules", "@scope", "x"), "@scope/x", "1.0.0")
        pkg(os.path.join(nm, "tar"), "tar", "7.5.11")
        pkg(os.path.join(nm, "tar", "node_modules", "minipass"), "minipass", "7.1.2")
        pkg(os.path.join(nm, "tar", "test", "fixtures", "node_modules", "evil"), "evil", "0.0.1")  # not installed
        os.symlink(os.path.join(nm, ".pnpm", "vite@8.2.1", "node_modules", "vite"), os.path.join(nm, "vite"))
        self.assertEqual(sbvulns.npm_tree(self.d), {("vite", "8.2.1"), ("@scope/x", "1.0.0"), ("tar", "7.5.11"),
                                                     ("minipass", "7.1.2")})

    def test_global_npm_tools_each_own_their_dependencies(self):
        nm = os.path.join(self.d, "lib", "node_modules")
        pkg(os.path.join(nm, "deploycli"), "deploycli", "50.0.0")
        pkg(os.path.join(nm, "deploycli", "node_modules", "tar"), "tar", "7.5.11")
        pkg(os.path.join(nm, "@acme", "tool"), "@acme/tool", "1.2.0")
        g = sbvulns.npm_globals(nm)
        self.assertEqual(g["deploycli"], {("deploycli", "50.0.0"), ("tar", "7.5.11")})
        self.assertEqual(g["@acme/tool"], {("@acme/tool", "1.2.0")})
        f = {"name": "tar", "fixed": ["7.5.18"]}
        self.assertEqual(sbvulns.fix_hint(f, "ada", "npm -g deploycli"),
                         "npm i -g deploycli@latest (it brings tar (fixed in 7.5.18))")

    def test_python_dists(self):
        meta = os.path.join(self.d, "lib", "python3.14", "site-packages", "Jinja2-3.1.2.dist-info", "METADATA")
        os.makedirs(os.path.dirname(meta))
        with open(meta, "w") as f:
            f.write("Metadata-Version: 2.1\nName: Jinja2\nVersion: 3.1.2\n\nbody\n")
        self.assertEqual(sbvulns.py_tree(self.d), {("jinja2", "3.1.2")})


class Scan(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.d)

    def test_osv_finding_is_exploited_when_its_cve_is_on_cisas_list(self):
        inv = {("npm", "tar", "7.5.11"): [("ada", "npm -g deploycli")]}
        fake = Fake(batch={("npm", "tar", "7.5.11"): ["GHSA-aaaa"]},
                    vulns={"GHSA-aaaa": {"id": "GHSA-aaaa", "aliases": ["CVE-2099-1"], "summary": "path traversal",
                                         "database_specific": {"severity": "HIGH"},
                                         "affected": [{"package": {"ecosystem": "npm", "name": "tar"},
                                                       "ranges": [{"events": [{"introduced": "0"}, {"fixed": "6.2.1"},
                                                                              {"introduced": "7.0.0"},
                                                                              {"fixed": "7.5.18"}]}]}]}})
        f = sbvulns.scan(inv, {"CVE-2099-1": {"cveID": "CVE-2099-1"}}, self.d, fake)
        self.assertEqual(len(f), 1)
        self.assertTrue(f[0]["exploited"])
        self.assertEqual((f[0]["severity"], f[0]["fixed"]), ("HIGH", ["7.5.18"]))  # only fixes newer than installed
        sbvulns.scan(inv, {}, self.d, fake)                                           # the record comes from the cache
        self.assertEqual(sum(u.startswith(sbvulns.OSV_VULN) for u in fake.calls), 1)

    def test_cisa_entry_for_another_makers_program_is_not_exploited_here(self):
        """One CVE covers the original C library (on CISA's list) and an independent Go port (a memory-use bug):
        the port's finding keeps its own severity and only notes where the attacks are."""
        inv = {("Go", "github.com/someone/brotli", "v1.1.2"): [("ada", "go install scanner")],
               ("npm", "@vitejs/plugin-x", "1.0.0"): [("ada", "npm -g x")]}
        fake = Fake(batch={("Go", "github.com/someone/brotli", "v1.1.2"): ["GO-2099-1"],
                           ("npm", "@vitejs/plugin-x", "1.0.0"): ["GHSA-cccc"]},
                    vulns={"GO-2099-1": {"id": "GO-2099-1", "aliases": ["CVE-2099-5"], "summary": "excess memory"},
                           "GHSA-cccc": {"id": "GHSA-cccc", "aliases": ["CVE-2099-6"], "summary": "rce"}})
        kev = {"CVE-2099-5": {"cveID": "CVE-2099-5", "vendorProject": "Google", "product": "Brotli"},
               "CVE-2099-6": {"cveID": "CVE-2099-6", "vendorProject": "Vitejs", "product": "Vite"}}
        f = {x["name"]: x for x in sbvulns.scan(inv, kev, self.d, fake)}
        self.assertFalse(f["github.com/someone/brotli"]["exploited"])
        self.assertEqual(f["github.com/someone/brotli"]["exploited_elsewhere"], "Google Brotli")
        self.assertTrue(f["@vitejs/plugin-x"]["exploited"])                        # the scope is the vendor
        self.assertTrue(sbvulns.kev_applies({"vendorProject": "Google", "product": "Brotli"}, "PyPI", "brotli"))
        self.assertTrue(sbvulns.kev_applies({"vendorProject": "Go", "product": "net"}, "Go", "golang.org/x/net"))

    def test_exploited_cve_no_advisory_ties_to_a_package_is_found_by_name_and_version_text(self):
        """CISA lists it before any advisory names the npm package; OSV only has the CVE with ranges as text."""
        today = time.strftime("%Y-%m-%d")
        rng = [{"introduced": "8.2.0"}, {"fixed": "8.2.5"}]
        cve = {"id": "CVE-2099-2", "aliases": ["GHSA-bbbb"], "affected": [{"ranges": [{
            "type": "GIT", "events": [], "database_specific": {"extracted_events": [
                {"strategy": "StringRangeExpression", "range": [{"introduced": "6.0.0"}, {"fixed": "6.4.6"}]},
                {"strategy": "StringRangeExpression", "range": rng}]}}]}]}
        kev = {"CVE-2099-2": {"cveID": "CVE-2099-2", "product": "Vite", "dateAdded": today,
                              "vulnerabilityName": "Vite dev server code execution"}}
        inv = {("npm", "vite", "8.2.1"): [("machine", "T3 1.0.0")], ("npm", "vite", "8.2.5"): [("ada", "T3 1.0.1")]}
        f = sbvulns.scan(inv, kev, self.d, Fake(vulns={"CVE-2099-2": cve}))
        self.assertEqual([(x["version"], x["exploited"], x["fixed"]) for x in f], [("8.2.1", True, ["8.2.5"])])
        old = {"CVE-2099-2": dict(kev["CVE-2099-2"], dateAdded="1990-01-01")}  # old entries: advisories exist
        self.assertEqual(sbvulns.scan(inv, old, self.d, Fake(vulns={"CVE-2099-2": cve})), [])

    def test_a_failed_check_keeps_the_last_findings(self):
        fake = Fake(batch={("npm", "tar", "7.5.11"): ["GHSA-aaaa"]},
                    vulns={"GHSA-aaaa": {"id": "GHSA-aaaa", "aliases": [], "affected": []}})
        old = sbvulns.inventory
        self.addCleanup(setattr, sbvulns, "inventory", old)
        sbvulns.inventory = lambda *a, **k: {("npm", "tar", "7.5.11"): [("machine", "npm -g tar")]}
        r = sbvulns.run({}, self.d, fake)
        self.assertEqual((r["ok"], len(r["findings"])), (True, 1))

        def down(url, body=None):
            raise OSError("no network")
        os.unlink(os.path.join(self.d, "vulns-cache", "kev.json"))
        r = sbvulns.run({}, self.d, down)
        self.assertEqual((r["ok"], len(r["findings"])), (False, 1))
        self.assertIn("no network", r["error"])
        self.assertEqual(oct(os.stat(os.path.join(self.d, "vulns.json")).st_mode & 0o777), "0o644")


FINDINGS = [
    {"eco": "npm", "name": "vite", "version": "8.2.1", "id": "CVE-2099-2", "aliases": [], "severity": "CRITICAL",
     "exploited": True, "fixed": ["8.2.5"], "used_by": [["machine", "T3 1.0.0"]]},
    {"eco": "npm", "name": "tar", "version": "7.5.11", "id": "GHSA-aaaa", "aliases": ["CVE-2099-1"],
     "severity": "CRITICAL", "exploited": False, "fixed": ["7.5.18"], "used_by": [["ada", "npm -g deploycli"]]},
    {"eco": "PyPI", "name": "jinja2", "version": "3.1.2", "id": "GHSA-cccc", "aliases": [], "severity": "HIGH",
     "exploited": False, "fixed": ["3.1.4"], "used_by": [["rowan", "uv tool thing"]]},
]


class Alerts(unittest.TestCase):
    def test_health_alerts_and_who_sees_what(self):
        health = load("health_vulns", os.path.join(ROOT, "lib", "sharedbox-health"))
        path = os.path.join(sb.STATE_DIR, "vulns.json")
        self.addCleanup(lambda: os.path.exists(path) and os.unlink(path))
        with open(path, "w") as f:
            json.dump({"checked": time.time(), "ok": True, "findings": FINDINGS}, f)
        p = health.vuln_problems()
        self.assertEqual([lvl for lvl, _ in p], ["red", "yellow"])
        self.assertIn("vite 8.2.1", p[0][1])
        self.assertIn("CVE-2099-2", p[0][1])
        self.assertIn("fixed in 8.2.5", p[0][1])
        self.assertIn("tar", p[1][1])
        self.assertEqual(health.vuln_problems(), p)                    # same text while nothing changes (dedup)
        self.assertIn("hasn't run", health.vuln_problems(now=time.time() + 4 * 86400)[0][1])

        box = load("box_vulns", os.path.join(ROOT, "lib", "box"))
        rep = {"findings": FINDINGS}
        mine = box.vulns_view(rep, "ada", admin=False)                 # the machine's tools and ada's own
        self.assertEqual([r["name"] for r in mine], ["vite", "tar"])
        self.assertEqual([r["name"] for r in box.vulns_view(rep, "alice", admin=True)], ["vite", "tar", "jinja2"])


if __name__ == "__main__":
    unittest.main()
