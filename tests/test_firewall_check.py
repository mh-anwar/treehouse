"""treehouse-firewall-check (nix/tools): follows the firewall's own input rules for a new SSH connection. The rules
below are what `nft -j` prints for the table nix/parts/firewall.nix makes."""
import copy
from importlib.machinery import SourceFileLoader
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401

TOOL = Path(__file__).resolve().parents[1] / "nix" / "tools" / "treehouse-firewall-check"
loader = SourceFileLoader("treehouse_firewall_check", str(TOOL))
fw = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(fw)


def eq(left, right, op="=="):
    return {"match": {"op": op, "left": left, "right": right}}


def pay(proto, field):
    return {"payload": {"protocol": proto, "field": field}}


IIF = {"meta": {"key": "iifname"}}
ACCEPT, DROP = {"accept": None}, {"drop": None}
TRUSTED = [eq(IIF, {"set": ["lo", "tailscale0"]}), ACCEPT]
STATE = [{"vmap": {"key": {"ct": {"key": "state"}}, "data": {"set": [
    ["invalid", DROP], ["established", ACCEPT], ["related", ACCEPT], ["new", {"jump": {"target": "input-allow"}}],
    ["untracked", {"jump": {"target": "input-allow"}}]]}}}]
INPUT = [TRUSTED, [eq(pay("icmpv6", "type"), "echo-reply"), ACCEPT], STATE]
LAN_SSH = [eq(pay("ip", "saddr"), {"set": [{"prefix": {"addr": "10.0.0.0", "len": 8}},
                                           {"prefix": {"addr": "192.168.0.0", "len": 16}}]}),
           eq(pay("tcp", "dport"), {"set": [22, 2222]}), ACCEPT]
LAN_SSH6 = [eq(pay("ip6", "saddr"), {"prefix": {"addr": "fd00::", "len": 8}}), eq(pay("tcp", "dport"), 22), ACCEPT]
OTHERS = [[eq(pay("udp", "dport"), 41641), ACCEPT],
          [eq({"concat": [{"meta": {"key": "l4proto"}}, pay("th", "dport")]}, "@temp-ports"), ACCEPT],
          [eq(pay("icmp", "type"), "echo-request"), ACCEPT],
          [eq(pay("icmpv6", "type"), {"set": ["nd-redirect", 139]}, "!="), ACCEPT],
          [eq(pay("ip6", "daddr"), {"prefix": {"addr": "fe80::", "len": 64}}), eq(pay("udp", "dport"), 546), ACCEPT]]
ALLOW = OTHERS + [LAN_SSH, LAN_SSH6]


def table(rules=INPUT, allow=ALLOW, policy="drop", temp=(), extra=()):
    where = {"family": "inet", "table": "nixos-fw"}
    doc = [{"metainfo": {"version": "1.1.7"}}, {"table": {"family": "inet", "name": "nixos-fw"}},
           {"chain": {**where, "name": "rpfilter", "hook": "prerouting", "policy": "drop"}},
           {"chain": {**where, "name": "input", "hook": "input", "policy": policy}},
           {"chain": {**where, "name": "input-allow"}},
           {"set": {**where, "name": "temp-ports", **({"elem": list(temp)} if temp else {})}}]
    for chain, rs in (("input", rules), ("input-allow", allow)):
        doc += [{"rule": {**where, "chain": chain, "expr": copy.deepcopy(r)}} for r in rs]
    return {"nftables": doc + list(extra)}


# Tailscale's own rule, in the table iptables-nft keeps
TS = [{"table": {"family": "ip", "name": "filter"}},
      {"chain": {"family": "ip", "table": "filter", "name": "INPUT", "hook": "input", "policy": "accept"}},
      {"rule": {"family": "ip", "table": "filter", "chain": "INPUT",
                "expr": [eq(IIF, "tailscale0"), {"counter": {"packets": 1, "bytes": 1}}, ACCEPT]}}]


class Judge(unittest.TestCase):
    def ok(self, side="tailscale", **kw):
        return fw.check(side, table(**kw))[0]

    def test_the_modules_firewall_passes(self):
        self.assertTrue(self.ok())
        self.assertTrue(self.ok("lan"))

    def test_dropping_tailscale_fails_whatever_tailscales_own_table_says(self):
        self.assertFalse(self.ok(rules=INPUT[1:], extra=TS))      # the local network's rule doesn't help Tailscale
        self.assertFalse(self.ok(rules=[[eq(IIF, "lo"), ACCEPT], *INPUT[1:]], extra=TS))
        self.assertFalse(self.ok(rules=[[eq(IIF, "tailscale0"), eq(pay("tcp", "dport"), 22), DROP], *INPUT]))
        self.assertFalse(self.ok(rules=[], extra=TS))

    def test_dropping_the_local_network_fails_without_tailscale(self):
        self.assertFalse(self.ok("lan", allow=OTHERS))
        self.assertTrue(self.ok(allow=OTHERS))                    # with it, everything comes in over Tailscale

    def test_a_missing_table_fails(self):
        self.assertFalse(fw.check("tailscale", {"nftables": TS})[0])

    def test_other_ways_to_let_ssh_in_pass(self):
        ssh = [eq(pay("tcp", "dport"), 22), ACCEPT]
        rest = INPUT[1:]
        for allow in ([ssh], [[eq(IIF, "tailscale0"), *ssh]], [[eq(IIF, "tail*"), *ssh]],
                      [[eq(pay("tcp", "dport"), {"range": [20, 30]}), ACCEPT]],
                      [[eq(pay("ip", "saddr"), {"prefix": {"addr": "100.64.0.0", "len": 10}}), *ssh]],
                      [[{"counter": {"packets": 0, "bytes": 0}}, ACCEPT]]):
            self.assertTrue(self.ok(rules=rest, allow=allow), allow)
        self.assertTrue(self.ok(rules=rest, policy="accept", allow=[]))
        self.assertTrue(self.ok(rules=rest, allow=OTHERS, temp=[{"concat": ["tcp", 22]}]))
        self.assertFalse(self.ok(rules=rest, allow=OTHERS, temp=[{"concat": ["udp", 22]}]))

    def test_a_condition_it_cant_judge_never_counts_against_the_version(self):
        unknown = eq({"meta": {"key": "mark"}}, 7)
        self.assertTrue(self.ok(rules=[[unknown, DROP], *INPUT]))
        self.assertTrue(self.ok(rules=[[{"limit": {"rate": 10, "per": "second"}}, DROP], *INPUT]))
        self.assertTrue(self.ok(rules=[[unknown, ACCEPT]]))
        self.assertTrue(self.ok(rules=[[eq(pay("ip", "saddr"), "100.64.0.9"), DROP], *INPUT]))   # one peer only
        self.assertFalse(self.ok(rules=[[eq(pay("ip", "saddr"), "10.0.0.9"), ACCEPT], *INPUT[1:]]))


class Program(unittest.TestCase):
    def go(self, config, nft):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(fw, "CONFIG", os.path.join(d, "firewall")), \
                mock.patch.object(fw.subprocess, "run", side_effect=nft), redirect_stdout(io.StringIO()) as out:
            if config:
                Path(fw.CONFIG).write_text(config)
            return fw.main(), out.getvalue()

    def nft(self, doc):
        def run(cmd, **kw):
            return mock.Mock(stdout=json.dumps(doc))
        return run

    def test_exit_codes(self):
        self.assertEqual(self.go("tailscale\n", self.nft(table()))[0], 0)
        self.assertEqual(self.go("tailscale\n", self.nft(table(rules=[])))[0], 3)
        self.assertEqual(self.go("tailscale\n", self.nft({"nftables": TS}))[0], 3)

    def test_firewall_off_never_asks_nft(self):
        self.assertEqual(self.go(None, AssertionError("nft was run"))[0], 0)

    def test_unreadable_rules_are_no_verdict(self):
        for e in (FileNotFoundError("nft"), fw.subprocess.CalledProcessError(1, "nft")):
            rc, out = self.go("tailscale\n", e)
            self.assertEqual(rc, 0)
            self.assertIn("couldn't judge", out)
        self.assertEqual(self.go("tailscale\n", lambda *a, **k: mock.Mock(stdout="{"))[0], 0)


if __name__ == "__main__":
    unittest.main()
