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
        value = int(value[:9]) if len(value) <= 9 else MAX_FREES
    return min(MAX_FREES, max(0, value)) if type(value) is int else 0


def ready_dependents(rows, task):
    """Count an unfinished direct dependent only when this is its last blocker."""
    return frees_count(len({row["id"] for row in rows if row.get("state") == "blocked"
                            and set(row.get("waits_for") or ()) == {task}}))


def choose(waiting, running, now, boosted):
    """Return (pid, uses boost, reason). An old job or a wide head gets its turn even under a steady stream."""
    cost = Counter()
    for rec in running:
        cost[rec["uid"]] += rec["w"]

    def age(p):
        return waiting[p]["since"], p

    def priority(rec):
        return rec["interactive"] and now - boosted.get(rec["uid"], -BOOST_INTERVAL) >= BOOST_INTERVAL

    oldest = min(waiting, key=age)
    if now - waiting[oldest]["since"] >= MAX_WAIT:
        return oldest, False, "age"

    # Establish the account and width without inspecting a single plan hint.
    head = min(waiting, key=lambda p: (cost[waiting[p]["uid"]], not priority(waiting[p]), age(p)))
    lead = waiting[head]
    boost = priority(lead)
    peers = [p for p, r in waiting.items() if r["uid"] == lead["uid"] and r["w"] == lead["w"]
             and r["interactive"] == lead["interactive"]]
    if lead["skips"] >= MAX_SKIPS:
        return head, boost, "age"
    pid = min(peers, key=lambda p: (-waiting[p]["frees"], -waiting[p]["priority"], age(p)))
    return pid, boost, "plan" if pid != head else "foreground" if boost else "weight"


def hold_last(rec, now, free, recent, expected):
    """Optional one-tick grace for a second foreground request, never a permanent reservation."""
    return (free == rec["w"] == 1 and not rec["interactive"] and now - rec["since"] < GRACE
            and expected >= 10 and any(uid != rec["uid"] and now - at < RECENT for uid, at in recent.items()))
