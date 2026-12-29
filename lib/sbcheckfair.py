"""One admission at a time. Only the daemon supplies account, clock and foreground status."""

from collections import Counter

BOOST_INTERVAL = 30
MAX_WAIT = 120
MAX_SKIPS = 3
MAX_FREES = 8
RECENT = 5
GRACE = 1


def frees_count(value):
    """An optional hint from the plan, never an account priority."""
    if isinstance(value, str) and value.isascii() and value.isdigit():
        value = int((value.lstrip("0") or "0")[:9])
    return min(MAX_FREES, max(0, value)) if type(value) is int else 0


def ready_dependents(rows, task):
    """Count an unfinished direct dependent only when this is its last blocker."""
    return frees_count(len({row["id"] for row in rows if row.get("state") == "blocked"
                            and set(row.get("waits_for") or ()) == {task}}))


def choose(waiting, running, now, boosted, aged):
    """Select the account, width and class. Every grant consumes one place in line."""
    cost = Counter()
    for rec in running:
        cost[rec["uid"]] += rec["w"]

    def priority(rec):
        return rec["interactive"] and now - boosted.get(rec["uid"], -BOOST_INTERVAL) >= BOOST_INTERVAL

    # A backlog can claim one turn, even if every check in it arrived together.
    eligible = (p for p, r in waiting.items() if now - r["ticket"][0] >= MAX_WAIT
                and now - aged.get(r["uid"], -MAX_WAIT) >= MAX_WAIT)
    oldest = min(eligible, key=lambda p: waiting[p]["ticket"], default=None)
    if oldest is not None:
        return oldest, False, "age"
    head = min(waiting, key=lambda p: (cost[waiting[p]["uid"]], not priority(waiting[p]), waiting[p]["ticket"]))
    boost = priority(waiting[head])
    return head, boost, "foreground" if boost else "weight"


def same_share(a, b):
    return a["uid"] == b["uid"] and a["w"] == b["w"] and a["interactive"] == b["interactive"]


def rank(waiting, head, reason):
    """Only interchangeable jobs can trade places. Keep actual arrival times for age and deferrals."""
    peers = [p for p, r in waiting.items() if same_share(waiting[head], r)]
    oldest = min(peers, key=lambda p: (waiting[p]["since"], p))
    if reason == "age" or waiting[oldest]["skips"] >= MAX_SKIPS:
        return oldest, reason
    pid = min(peers, key=lambda p: (-waiting[p]["frees"], -waiting[p]["priority"], waiting[p]["since"], p))
    return pid, "plan" if pid != oldest else reason


def hold_last(rec, now, free, recent, expected):
    """Optional one-tick grace for a second foreground request, never a permanent reservation."""
    return (free == rec["w"] == 1 and not rec["interactive"] and now - rec["ticket"][0] < GRACE
            and expected >= 10 and any(uid != rec["uid"] and now - at < RECENT for uid, at in recent.items()))
