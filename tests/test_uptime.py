"""The dashboard can be down even on a machine that still answers SSH."""
import json
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "lib"))
import sbuptime as up


class Availability(unittest.TestCase):
    def test_partition_and_blind_observer(self):
        rows = [{"ts": 1}]
        for t in (60, 120, 180, 600, 660):
            probes = up.sample({"oakbox": "100.64.0.1", "birchbox": "100.64.0.2"}, 8090,
                               lambda ip, port, t=t: ip.endswith(".1") or t in (60, 660))
            rows.append({"ts": t, "dashboards": probes})
        stats = up.summary(rows + rows[::-1], 0, 720)
        self.assertEqual(stats["birchbox"], {"answered_pct": 33.333, "down_s": 240, "longest_down_s": 180,
                                                "unknown_s": 360, "last": 660, "ok": True})
        self.assertEqual(stats["oakbox"]["answered_pct"], 100)
        self.assertEqual(stats["oakbox"]["unknown_s"], 360)
        self.assertIn("unobserved", next(up.lines(stats)))

    def test_rolling_upgrade_and_clock_steps(self):
        self.assertFalse(up.summary([{"ts": 10}, {"ts": 300, "dashboards": {"local": True}}], 0, 100))
        self.assertIsNone(up.summary([{"ts": 10, "dashboards": {"local": True}}], 0, 10)["local"]["answered_pct"])


class PublicAvailability(unittest.TestCase):
    def setUp(self):
        self.cfg = {"PUBLIC_MODE": "cloudflare", "PUBLIC_URL": "https://house.example.org", "PUBLIC_UPTIME": "on",
                    "CF_TEAM_DOMAIN": "oak.cloudflareaccess.com"}
    login = (302, "https://oak.cloudflareaccess.com/cdn-cgi/access/login/house.example.org?token=private", b"")

    def test_fresh_install_upgrade_and_disabled_config_never_connect(self):
        run = mock.Mock()
        for cfg in ({}, {"PUBLIC_UPTIME": "on"}, dict(self.cfg, PUBLIC_UPTIME="off"),
                    dict(self.cfg, PUBLIC_MODE=""), dict(self.cfg, PUBLIC_UPTIME="https://example.org/healthz?key=private"),
                    dict(self.cfg, PUBLIC_URL="https://user@house.example.org"), dict(self.cfg, PUBLIC_URL="http://example.org"),
                    dict(self.cfg, PUBLIC_UPTIME="https://127.0.0.1/healthz")):
            self.assertIsNone(up.public_sample(cfg, run))
        run.assert_not_called()

    def test_independent_observer_checks_both_routes_without_hosting_the_site(self):
        cfg = {"PUBLIC_UPTIME": "https://house.example.org/_box/healthz",
               "PUBLIC_UPTIME_TEAM": "oak.cloudflareaccess.com"}
        target = up.public_target(cfg)
        self.assertEqual(target, up.public_target(self.cfg))
        get = mock.Mock(side_effect=[self.login, (405, "", b"This address only takes messages from GitHub.")])
        self.assertEqual(up.public_probe(target, get), {"entry": "login", "gate": "ok"})
        self.assertEqual(get.call_args_list, [mock.call("house.example.org", "/_box/healthz"),
                                              mock.call("house.example.org", "/_hook/github")])
        for invalid in ("oak.example.com", "oak.cloudflareaccess.com/other", "https://oak.cloudflareaccess.com"):
            self.assertIsNone(up.public_target(dict(cfg, PUBLIC_UPTIME_TEAM=invalid)))
        for value in ("on", "off", "https://house.example.org/healthz"):
            self.assertIsNone(up.public_target(dict(cfg, PUBLIC_UPTIME=value)))

    def test_access_login_and_down_tunnel_are_distinct(self):
        target = up.public_target(self.cfg)
        get = mock.Mock(side_effect=[self.login, (502, "", b"error")])
        self.assertEqual(up.public_probe(target, get), {"entry": "login", "gate": "down"})
        self.assertEqual(get.call_args_list, [mock.call("house.example.org", "/_box/healthz"),
                                              mock.call("house.example.org", "/_hook/github")])
        get = mock.Mock(side_effect=[self.login, (405, "", b"<p>This address only takes messages from GitHub.</p>")])
        self.assertEqual(up.public_probe(target, get), {"entry": "login", "gate": "ok"})
        get = mock.Mock(return_value=self.login)
        self.assertEqual(up.public_probe(target, get), {"entry": "login", "gate": "unknown"})
        get = mock.Mock(return_value=(302, "https://other.example.org/login/moved", b""))
        self.assertEqual(up.public_probe(target, get), {"entry": "unknown", "gate": "unknown"})
        self.assertEqual(get.call_count, 2)

    def test_proxy_and_unexpected_page(self):
        target = up.public_target({"PUBLIC_UPTIME": "https://proxy.example.org/healthz"})
        for response, state in (((200, "", b"ok"), "ok"), ((200, "", b"unexpected"), "unknown"),
                                ((302, "/oauth2/start", b""), "login"), ((503, "", b""), "down")):
            get = mock.Mock(return_value=response)
            self.assertEqual(up.public_probe(target, get), {"entry": state})
            get.assert_called_once_with("proxy.example.org", "/healthz")

    def test_verified_tls_to_resolved_address_sends_only_get_and_no_credentials(self):
        import io
        host = "house.example.org"
        dns = [(2, 1, 6, "", ("1.1.1.1", 443))]
        with mock.patch.object(up.socket, "getaddrinfo", return_value=dns), mock.patch.object(up.socket, "socket") as raw, \
                mock.patch.object(up.ssl, "create_default_context") as tls:
            secure = tls.return_value.wrap_socket.return_value.__enter__.return_value
            secure.makefile.return_value = io.BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
            self.assertEqual(up._get(host, "/healthz"), (200, "", b"ok"))
            sock = raw.return_value.__enter__.return_value
            sock.connect.assert_called_once_with(("1.1.1.1", 443))
            tls.return_value.wrap_socket.assert_called_once_with(sock, server_hostname=host)
            request = secure.sendall.call_args.args[0].splitlines()
            self.assertEqual(request, [b"GET /healthz HTTP/1.1", b"Host: house.example.org", b"Connection: close",
                                       b"Cache-Control: no-cache", b""])

    def test_observer_failures_and_non_public_addresses_do_not_mean_downtime(self):
        run = mock.Mock(side_effect=subprocess.TimeoutExpired("probe", 10))
        self.assertEqual(up.public_sample(self.cfg, run)["entry"], "unknown")
        self.assertNotIn("private", run.call_args.kwargs["input"])
        dns = [(2, 1, 6, "", ("100.64.0.1", 443)), (10, 1, 6, "", ("::1", 443))]
        with mock.patch.object(up.socket, "getaddrinfo", return_value=dns), mock.patch.object(up.socket, "socket") as sock:
            self.assertEqual(up.public_probe(up.public_target(self.cfg)), {"entry": "unknown", "gate": "unknown"})
            sock.assert_not_called()

    def test_only_current_sustained_outages_alert_and_gaps_break_streaks(self):
        probe = up.public_sample(self.cfg, mock.Mock(return_value=mock.Mock(stdout=json.dumps(
            {"entry": "login", "gate": "down", "body": "private"}))))
        self.assertNotIn("private", json.dumps(probe))
        rows = [{"ts": t, "public": probe} for t in (60, 120, 180)]
        stats = up.public_summary(self.cfg, rows, 0, 240)
        self.assertEqual(stats["entry"]["answered_pct"], 100)
        self.assertEqual(stats["gate"]["down_s"], 180)
        self.assertIn("sign-in reachable", next(up.public_lines(stats)))
        alert = up.public_problems(stats)[0][1]
        self.assertIn("tunnel", alert)
        import sbproblems
        self.assertEqual(sbproblems.classify(alert, "oak", "owner")["kind"], "public-site")
        self.assertIn("public-site", sbproblems.URGENT)
        for now, extra in ((301, []), (240, [{"ts": 210, "public": dict(probe, gate="ok")}]),
                           (240, [{"ts": 120, "public": dict(probe, gate="unknown")}])):
            self.assertEqual(up.public_problems(up.public_summary(self.cfg, rows + extra, 0, now)), [])
        self.assertFalse(up.public_summary(dict(self.cfg, PUBLIC_URL="https://new.example.org"), rows, 0, 240))

    def test_sustained_loss_requests_existing_check_and_recovers(self):
        sample = dict(key=up.public_target(self.cfg)["key"], entry="login", gate="down")
        run = mock.Mock()
        state = None
        for ts in (60, 120, 300, 360):
            state = up.expedite(self.cfg, sample, state, ts, run)
        run.assert_not_called()
        for ts in range(420, 1320, 60):
            state = up.expedite(self.cfg, sample, state, ts, run)
        run.assert_called_once_with(["systemctl", "start", "--no-block", "sharedbox-health-check.service"],
                                    timeout=5, check=True)
        self.assertLessEqual(len(state["rows"]), 6)
        state = up.expedite(self.cfg, sample, state, 1320, run)
        self.assertEqual(run.call_count, 2)
        for recovery in (None, dict(sample, gate="ok"), dict(sample, gate="unknown")):
            self.assertEqual(up.expedite(self.cfg, recovery, state, 1380, run), {})
        for prior in (state, dict(state, key="old"), dict(state, rows=[{}])):
            self.assertNotIn("requested", up.expedite(self.cfg, sample, prior, 10, run))
        self.assertEqual(run.call_count, 2)

    def test_failed_request_retries_on_the_next_sample(self):
        run = mock.Mock(side_effect=[subprocess.TimeoutExpired("systemctl", 5), None])
        sample = dict(key=up.public_target(self.cfg)["key"], entry="down")
        state = {}
        for ts in (60, 120, 180, 240):
            state = up.expedite(self.cfg, sample, state, ts, run)
        self.assertEqual(state["requested"], 240)


class LocalDashboard(unittest.TestCase):
    def test_local_check_uses_configured_port_and_never_guesses_a_missing_address(self):
        sb = mock.Mock()
        sb.cfg_int.return_value = 9000
        sb.tailscale_ip4.return_value = "100.64.0.2"
        for bind, expected in [("tailscale", "100.64.0.2"), ("0.0.0.0", "127.0.0.1"),
                               ("::", "::1"), ("192.0.2.8", "192.0.2.8")]:
            sb.load_config.return_value = {"WEB_BIND": bind}
            with mock.patch.object(up, "answers", return_value=True) as probe:
                self.assertTrue(up.local_dashboard(sb))
                probe.assert_called_once_with(expected, 9000)
        sb.load_config.return_value = {}
        sb.tailscale_ip4.return_value = ""
        self.assertFalse(up.local_dashboard(sb))
