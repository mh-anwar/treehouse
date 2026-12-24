"""What keeps one account out of another's: the ports people sign in through, account numbers, the request agent's sandbox, and a
damaged list of accounts."""
import os
import re
import socket
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402
sys.path.insert(0, sbtestenv.LIB)
import sbadmincore as core  # noqa: E402
import sbcommon as sb  # noqa: E402
import sbreqagent as ra  # noqa: E402

CFG = dict(sb.DEFAULTS, OWNER_SITE_T3="3775 /home/old", OWNER_T3_PORT="3773")


class Ports(unittest.TestCase):
    def rules(self, uids, *new):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(core, "SYSTEMD_DIR", d), \
                mock.patch.object(sb, "friend_users", return_value={str(u): {"uid": u} for u in uids}):
            core.write_port_rules(CFG, *new)
            return {u: {int(p) for p in re.findall(r"SocketBindDeny=tcp:(\d+)", open(os.path.join(d, u, core.PORTS_DROPIN)).read())}
                    for u in os.listdir(d)}

    def test_nobody_gets_a_port_others_sign_in_through(self):
        got = self.rules([2000, 2001], 2002)
        self.assertEqual(sorted(got), ["sharedbox-shared.slice.d", "user-2000.slice.d", "user-2001.slice.d", "user-2002.slice.d"])
        ours = {8090, 8091, 8484, 3773, 3774, 3775}
        for unit, ports in got.items():
            self.assertLessEqual(ours, ports, unit)
        self.assertEqual(got["user-2000.slice.d"] - ours, {20100, 20199, 20200, 20299})     # the new account's too
        self.assertEqual(got["sharedbox-shared.slice.d"] - ours, {20000, 20099, 20100, 20199, 20200, 20299})
        self.assertLess(len(sb.service_ports(CFG, range(2000, 2060))), 128 + 1)      # systemd takes 128 rules per unit

    def test_the_slice_name_is_the_real_one(self):
        import sbshared
        self.assertEqual(core.SHARED_SLICE, sbshared.SLICE)

    def test_t3_is_not_started_behind_another_accounts_listener(self):
        box = sbtestenv.load_box()
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
            check = box.foreign_listener("127.0.0.1", port) + "exit 0"
            self.assertEqual(subprocess.run(["bash", "-c", check]).returncode, 0)     # our own
            other = check.replace("$(id -u)", str(os.getuid() + 1))                     # seen by another account
            self.assertEqual(subprocess.run(["bash", "-c", other]).returncode, 1)
            self.assertEqual(subprocess.run(["bash", "-c", other.replace(f":{port:04X}", ":0001")]).returncode, 0)


class Numbers(unittest.TestCase):
    def test_a_removed_friends_number_is_never_given_out_again(self):
        def uid(reg, rosters=()):
            with mock.patch.object(core.pwd, "getpwall", return_value=[NS(pw_uid=0), NS(pw_uid=2001), NS(pw_uid=65534)]), \
                    mock.patch.object(core.grp, "getgrall", return_value=[NS(gr_gid=2001)]), \
                    mock.patch.object(core, "fed_state", return_value={"docs": dict(rosters)}):
                return core.next_uid(CFG, reg)
        self.assertEqual(uid({"users": {}}), 2002)                      # 2000 was somebody's once
        self.assertEqual(uid({"users": {}, "last_uid": 2004}), 2005)
        self.assertEqual(uid({"users": {}}, {"oakbox": {"users": {"alice": {"uid": 2007}}}}), 2008)
        with self.assertRaises(RuntimeError):
            uid({"users": {}, "last_uid": 2999})


class DamagedList(unittest.TestCase):
    def test_a_damaged_list_is_not_an_empty_one(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(sb, "REGISTRY", d + "/users.json"):
            self.assertEqual(sb.registry(), {"users": {}})              # a new machine
            core.save_registry({"users": {"alice": {}}})
            core.save_registry({"users": {"alice": {}, "bob": {}}})
            with open(sb.REGISTRY, "w") as f:
                f.write('{"users": {"alice"')
            self.assertEqual(sb.registry(), {"users": {"alice": {}, "bob": {}}})
            for p in ("", ".copy"):
                with open(sb.REGISTRY + p, "w") as f:
                    f.write("[]")
            with self.assertRaises(RuntimeError):
                sb.registry()


class RequestAgent(unittest.TestCase):
    def test_only_the_askers_home_can_be_written(self):
        with tempfile.TemporaryDirectory() as home:
            for n in ("alice", "bob", "moved-here"):
                os.mkdir(os.path.join(home, n))
            with mock.patch.object(ra, "_home", return_value=home + "/alice"), mock.patch.object(ra.pwd, "getpwall", return_value=[]):
                self.assertEqual(ra.homes_except("alice", home), [home + "/bob", home + "/moved-here"])
                argv = ra.sandbox_argv("alice", "true")
            props = dict(a.split("=", 1) for a in argv if "=" in a)
            self.assertEqual(props["ProtectSystem"], "strict")
            self.assertEqual(props["ReadWritePaths"], f"-{home}/alice -/srv/shared")
            for p in ("/etc/sharedbox", sb.STATE_DIR, "/nix/var/nix/daemon-socket"):
                self.assertIn("-" + p, props["InaccessiblePaths"].split())

    def test_the_system_configuration_and_whole_proc_are_out_of_reach(self):
        for c in ("nixos-rebuild switch", "sed -i s/a/b/ /etc/nixos/flake.nix", "nix-env -p /nix/var/nix/profiles/system --set x", "treehouse-switch"):
            self.assertTrue(ra.forbidden(c), c)
        self.assertEqual(ra.forbidden("chmod g+rw /srv/shared/app"), "")
        for t in ra.LOOK_TOOLS:         # a pattern on /proc or /sys also matches /proc/self/root/home/...
            self.assertNotRegex(t, r"cat [^)]*\*")


if __name__ == "__main__":
    unittest.main()
