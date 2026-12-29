"""Observed dashboard uptime from each machine, with explicit gaps when the observer was down."""
import concurrent.futures
import http.client
import ipaddress
import time


def answers(ip, port):
    # Only configured addresses. Never use environment proxies, DNS, cookies or redirects.
    conn = http.client.HTTPConnection(str(ipaddress.IPv4Address(ip)), port, timeout=2)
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


def summary(rows, since, now=None):
    """Give a sample at most two minutes of weight. Never extrapolate across a monitor outage."""
    now = time.time() if now is None else now
    history = {}
    for row in rows:
        ts = row.get("ts", 0)
        if since <= ts <= now:
            for name, value in row.get("dashboards", {}).items():
                if isinstance(value, bool):
                    history.setdefault(name, {})[ts] = value
    result = {}
    for name, points in history.items():
        times = sorted(points)
        up = down = longest = run = 0
        for start, end in zip(times, times[1:] + [now]):
            span = min(120, end - start)
            if points[start]:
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
