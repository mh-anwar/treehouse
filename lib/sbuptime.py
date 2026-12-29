"""Observed dashboard uptime from each machine, with explicit gaps when the observer was down."""
import concurrent.futures
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
import urllib.parse


def answers(ip, port):
    # Only configured addresses. Never use environment proxies, DNS, cookies or redirects.
    conn = http.client.HTTPConnection(str(ipaddress.ip_address(ip)), port, timeout=2)
    try:
        conn.request("GET", "/healthz")
        response = conn.getresponse()
        return response.status == 200 and response.read(3) == b"ok"
    except (OSError, http.client.HTTPException):
        return False
    finally:
        conn.close()


def sample(boxes, port, probe=answers):
    if not boxes:
        return {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        return dict(zip(boxes, pool.map(lambda ip: probe(ip, port), boxes.values())))


def summary(rows, since, now=None, *, explicit_gaps=False):
    """Give a sample at most two minutes of weight. Never extrapolate across a monitor outage."""
    now = time.time() if now is None else now
    history = {}
    for row in rows:
        ts = row.get("ts", 0)
        if since <= ts <= now:
            for name, value in row.get("dashboards", {}).items():
                if isinstance(value, bool) or (explicit_gaps and value is None):
                    history.setdefault(name, {})[ts] = value
    result = {}
    for name, points in history.items():
        times = sorted(points)
        up = down = longest = run = 0
        for start, end in zip(times, times[1:] + [now]):
            span = min(120, end - start)
            if points[start] is None:
                run = 0
            elif points[start]:
                up += span
                run = 0
            else:
                down += span
                run += span
                longest = max(longest, run)
            if end - start > span:
                run = 0
        result[name] = {"answered_pct": round(100 * up / (up + down), 3) if up + down else None,
                        "down_s": int(down), "longest_down_s": int(longest),
                        "unknown_s": int(now - since - up - down), "last": times[-1], "ok": points[times[-1]]}
    return result


def lines(stats):
    for name, r in sorted(stats.items()):
        pct = "collecting" if r["answered_pct"] is None else f'{r["answered_pct"]:.3f}% of observed time'
        yield (f'{name} dashboard answered {pct}, {r["down_s"]}s down, '
               f'longest interruption {r["longest_down_s"]}s, {r["unknown_s"]}s unobserved')


# Public observations never participate in election, routing or automatic restarts.
PUBLIC_LABELS = {"entry": "Public site", "gate": "Public tunnel to Treehouse"}
STATES = {"ok": True, "login": True, "down": False, "unknown": None}


def public_target(cfg):
    """Opt in to the installed public site, or a reverse proxy serving an existing health route."""
    setting = str(cfg.get("PUBLIC_UPTIME") or "").strip()
    installed = setting.lower() == "on"
    if installed:
        if str(cfg.get("PUBLIC_MODE") or "").strip().lower() != "cloudflare":
            return None
        setting = str(cfg.get("PUBLIC_URL") or "").strip()
    match = re.fullmatch(r"https://([a-z0-9.-]+)(?::443)?(/(?:_box/)?healthz|/)?", setting.lower())
    if not match:
        return None
    host = match[1]
    if len(host) > 253 or not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", host):
        return None
    team = str(cfg.get("CF_TEAM_DOMAIN" if installed else "PUBLIC_UPTIME_TEAM") or "").strip().lower()
    if not installed and team:
        # An independent observer needs only the two public names. It never enables the gate.
        if match[2] != "/_box/healthz" or not re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.cloudflareaccess\.com", team):
            return None
    cloud = installed or bool(team)
    path = "/_box/healthz" if cloud or match[2] == "/_box/healthz" else "/healthz"
    key = hashlib.sha256(f"{host} {path} {cloud} {team}".encode()).hexdigest()[:16]
    return {"host": host, "path": path, "team": team, "cloud": cloud, "key": key}


def _get(host, path):
    # Resolve once. Keep the DNS hostname for SNI, certificate verification and Host only.
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ctx = ssl.create_default_context()
    tried = False
    for family, kind, proto, _, dest in addresses:
        addr = ipaddress.ip_address(dest[0])
        if not addr.is_global or addr.is_multicast:
            continue
        tried = True
        with socket.socket(family, kind, proto) as sock:
            sock.settimeout(2)
            try:
                sock.connect(dest)
            except OSError:
                continue
            with ctx.wrap_socket(sock, server_hostname=host) as secure:
                secure.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\nCache-Control: no-cache\r\n\r\n".encode("ascii"))
                with http.client.HTTPResponse(secure) as response:
                    response.begin()
                    body = response.read(8192) if response.status in (200, 405) else b""
                    return response.status, response.getheader("Location", ""), body
    if addresses and not tried:
        raise ValueError("no public address")
    raise OSError("site unavailable")


def _probe(target, path, get):
    try:
        code, location, body = get(target["host"], path)
        if code >= 500:
            return "down"
        if path == "/_hook/github":
            # This existing POST-only route rejects GET before forwarding. Some sites protect it too.
            return "ok" if code == 405 and b"This address only takes messages from GitHub." in body else "unknown"
        if code == 200 and body.strip() == b"ok":
            return "ok"
        if code in (301, 302, 303, 307, 308):
            dest = urllib.parse.urlsplit(urllib.parse.urljoin("https://" + target["host"], location))
            if (dest.scheme == "https" and dest.hostname and dest.hostname in (target["host"], target["team"])
                    and dest.username is None and dest.port in (None, 443)
                    and dest.path.startswith(("/cdn-cgi/access/login/", "/login/", "/oauth2/"))):
                return "login"
        return "unknown"
    except (OSError, http.client.HTTPException):
        return "down"
    except ValueError:
        return "unknown"


def public_probe(target, get=_get):
    result = {"entry": _probe(target, target["path"], get)}
    if target["cloud"]:
        result["gate"] = _probe(target, "/_hook/github", get)
    return result


def public_sample(cfg, run=subprocess.run):
    """Bound even DNS and slow TLS reads. Store only a site fingerprint and enumerated results."""
    target = public_target(cfg)
    if not target:
        return None
    result = {"key": target["key"], "entry": "unknown"}
    if target["cloud"]:
        result["gate"] = "unknown"
    try:
        proc = run([sys.executable, "-I", os.path.abspath(__file__)], input=json.dumps(target),
                   timeout=10, capture_output=True, text=True, check=True)
        data = json.loads(proc.stdout)
        if isinstance(data, dict):
            for k in PUBLIC_LABELS:
                if data.get(k) in STATES:
                    result[k] = data[k]
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass  # an observer failure is not evidence of downtime
    return result


def public_summary(cfg, rows, since, now):
    target = public_target(cfg)
    if not target:
        return {}
    points = {r["ts"]: r["public"] for r in rows if since <= r.get("ts", 0) <= now
              and isinstance(r.get("public"), dict) and r["public"].get("key") == target["key"]}
    out = {}
    for k in PUBLIC_LABELS:
        samples = [(ts, points[ts].get(k)) for ts in sorted(points) if k in points[ts]]
        if not samples:
            continue
        measured = [{"ts": ts, "dashboards": {k: STATES.get(state)}} for ts, state in samples]
        stats = summary(measured, since, now, explicit_gaps=True).get(k, {})
        last, state = samples[-1]
        # The health job only alerts on a current uninterrupted series of failures.
        streak = 0
        previous = now
        for ts, value in reversed(samples):
            if value != "down" or previous - ts > 120:
                break
            streak += 1
            previous = ts
        out[k] = dict(stats, state=state if now - last <= 120 else "unknown",
                      failing=streak >= 3 and last - previous >= 120)
    return out


def expedite(cfg, sample, previous, now, run=subprocess.run):
    """Bring the usual health job forward on sustained loss. Keep its reporting and deduplication."""
    if not sample or "down" not in sample.values():
        return {}
    state = previous if isinstance(previous, dict) else {}
    if state.get("key") != sample["key"]:
        state = {}
    # A clock step or a new endpoint must not inherit a failure streak.
    rows = state.get("rows", [])
    if not isinstance(rows, list) or any(not isinstance(r, dict) or not isinstance(r.get("ts"), int)
                                         or r["ts"] >= now for r in rows):
        rows = []
    rows = rows[-5:] + [{"ts": now, "public": sample}]
    result = {"key": sample["key"], "rows": rows}
    sent = state.get("requested")
    if isinstance(sent, int) and 0 <= now - sent < 900:
        return dict(result, requested=sent)
    if public_problems(public_summary(cfg, rows, now - 600, now)):
        # The sample is already on disk. Never block the sampler on an audit or network delivery.
        try:
            run(["systemctl", "start", "--no-block", "sharedbox-health-check.service"],
                timeout=5, check=True)
        except (OSError, subprocess.SubprocessError):
            print("could not request an early health check", file=sys.stderr)
        else:
            result["requested"] = now
    return result


def public_problems(stats):
    if stats.get("entry", {}).get("failing"):
        return [("red", "the public site is unreachable from this machine. Check DNS, TLS and the public proxy.")]
    if stats.get("gate", {}).get("failing"):
        return [("red", "the public tunnel is unreachable from this machine. Check Cloudflare Tunnel and sharedbox-gate.")]
    return []


def public_lines(stats):
    for k, r in stats.items():
        state = {"ok": "answered", "login": "sign-in reachable", "down": "unreachable",
                 "unknown": "unconfirmed"}.get(r["state"], "unconfirmed")
        text = f"{PUBLIC_LABELS[k]} · {state}"
        if r.get("answered_pct") is not None:
            text += (f" · {r['answered_pct']:.3f}% of observed time · {r['down_s']}s down"
                     f" · {r['unknown_s']}s unobserved")
        yield text


def local_dashboard(sb):
    """Only the local, configured bind address. No peer, public DNS or proxy dependencies."""
    cfg = sb.load_config()
    bind = cfg.get("WEB_BIND", "tailscale")
    if bind == "tailscale":
        bind = sb.tailscale_ip4()
    if not bind:
        return False
    addr = ipaddress.ip_address(bind)
    if addr.is_unspecified:
        addr = ipaddress.ip_address("127.0.0.1" if addr.version == 4 else "::1")
    return answers(str(addr), sb.cfg_int(cfg, "WEB_PORT"))


if __name__ == "__main__":
    if sys.argv[1:] == ["--local"]:
        sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
        import sbcommon
        if not local_dashboard(sbcommon):
            sys.exit(1)
        print("ok")
    else:
        print(json.dumps(public_probe(json.load(sys.stdin))))
