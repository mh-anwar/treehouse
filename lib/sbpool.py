"""Convert a subscription pool's quota snapshots to weighted routing tiers.

For opt-in proxy adapters only. Never discover providers, log in or change
which accounts are eligible for routing here.
"""

from datetime import timedelta


def capacity(now, *, units, week, short, week_reset, short_reset, refused=False,
             retry=None, exhausted=False, failing=False):
    """Use remaining fractions and UTC datetimes. A refusal beats estimated credit."""
    waits = []
    if refused and (retry is None or retry > now):
        waits.append(retry)
    if week <= 0:
        waits.append(week_reset)
    if short <= 0:
        waits.append(short_reset)
    if exhausted and not waits:
        waits.append(retry)
    if waits:
        # Unknown resets are checked again on the next refresh, never projected
        # onto the longer billing period just because it is known.
        until = max(t if t and t > now else now + timedelta(minutes=5) for t in waits)
        return dict(tier=0, score=0.0, unavailable=True, retry_at=until.isoformat())

    def hours(end, default):
        if not end or end <= now:
            return default
        return max(1.0, (end - now).total_seconds() / 3600)

    # Estimate one full short window at 1/8 of a week. Leave room for
    # conversations already in flight even as the reset approaches.
    room = min(week / hours(week_reset, 168), short / (8 * hours(short_reset, 5)))
    taper = min(1.0, week / 0.20, short / 0.30)
    reserve = week <= 0.05 or short <= 0.10 or failing
    return dict(tier=1 if reserve else 2, score=room * units * taper,
                unavailable=False, retry_at=None)


def weights(rows):
    """Within a tier keep at least one share in five for a healthy peer.

    A single fast-resetting account must not get a whole burst of starts.
    Never increase the allocation of a near-empty reserve to meet this floor.
    """
    best = max((r["score"] for r in rows if r["tier"] == 2), default=0)
    scores = [max(best / 4, r["score"]) if r["tier"] == 2 else r["score"] for r in rows]
    totals = {tier: sum(s for r, s in zip(rows, scores) if r["tier"] == tier) for tier in (1, 2)}
    for row, score in zip(rows, scores):
        tier = row["tier"]
        # Positive weight keeps explicit model requests possible. The auto
        # adapter skips tier zero, including for an existing sticky session.
        yield (1, 40, 100)[tier], max(1, round(1000 * score / (totals.get(tier) or 1)))
