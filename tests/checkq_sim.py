"""Replay a clock in seconds against the real queue. No processes, files or live measurements."""
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
from sbcheckq import Queue  # noqa: E402


@dataclass(frozen=True)
class Job:
    at: int
    account: int
    seconds: int
    weight: int = 1
    interactive: bool = False
    frees: int = 0


def example():
    return [Job(0, 1, 60)] * 24 + [Job(1, a, 2, interactive=True) for a in (2, 3, 4)]


def backlog(count, seconds, newcomers=3, interactive=False):
    return [Job(0, 1, seconds)] * count + [Job(200, uid, 5, interactive=interactive)
                                         for uid in range(2, newcomers + 2)]


def scenarios():
    yield "cold", 12, example()
    yield "warm", 12, ([Job(0, 1, 10), Job(9, 2, 1, interactive=True)] +
                       [Job(10, 1, 60)] * 24 + [Job(11, a, 2, interactive=True) for a in (2, 3, 4)])
    yield "alone", 12, example()[:24]
    yield "four", 12, [Job(t, a, 10) for t in range(8) for a in range(1, 5) for _ in range(3)]
    yield "mixed", 8, [Job(0, 1, 10, 4), Job(0, 2, 10), Job(0, 2, 10), Job(0, 3, 5), Job(0, 4, 6),
                       Job(1, 1, 4), Job(2, 2, 4)]
    for name, interactive in (("overnight", True), ("agents", False)):
        yield name, 4, ([Job(0, 1, 10)] * 4 + [Job(1, 1, 10, 2)] +
                        [Job(t, 2 + t % 4, 2, interactive=interactive) for t in range(1, 181)])
    for count, seconds in ((60, 60), (120, 60), (180, 60), (300, 60), (1200, 10)):
        yield f"backlog-{count}", 12, backlog(count, seconds, interactive=True)
    yield "backlog-agents", 12, backlog(180, 60)
    yield "full-wave-agents", 12, backlog(120, 60, newcomers=12)
    yield "age-agents", 2, [Job(0, 1, 120), Job(0, 1, 180), Job(0, 1, 60), Job(100, 2, 5)]
    yield "graph", 4, ([Job(0, 1, 10)] * 4 + [Job(1, 1, 5), Job(1, 1, 5, frees=300)] +
                       [Job(1, a, 2, interactive=True) for a in (2, 3, 4)])


def percentile(values, pct):
    return sorted(values)[math.ceil(len(values) * pct / 100) - 1] if values else None


def replay(slots, jobs, mode="off", headroom=False):
    queue = Queue(slots, mode=mode, headroom=headroom)
    arrivals = defaultdict(list)
    for pid, job in enumerate(jobs):
        arrivals[job.at].append(pid)
    ends, starts = {}, {}
    work = Counter()
    now = 0

    def start(pid):
        job = jobs[pid]
        starts[pid] = now
        ends[pid] = now + job.seconds

    while len(starts) < len(jobs) or ends:
        for pid in sorted(p for p, end in ends.items() if end == now):
            del ends[pid]
            job = jobs[pid]
            work[job.account] += job.seconds * job.weight
            for other in queue.gone(pid, now):
                start(other)
        for pid in arrivals[now]:
            job = jobs[pid]
            if queue.add(pid, job.account, "check", now, job.weight, interactive=job.interactive, frees=job.frees) == "run":
                start(pid)
        for pid in queue.admit(now):
            start(pid)
        assert queue.used(now) <= slots and set(ends) == set(queue.running)
        if not ends and len(starts) == len(jobs):
            break
        now += 1
        if now > 86400:
            raise AssertionError("queue did not drain")

    waits = [starts[p] - j.at for p, j in enumerate(jobs)]
    interactive = [w for w, j in zip(waits, jobs) if j.interactive]
    by_account = {a: max(w for w, j in zip(waits, jobs) if j.account == a) for a in sorted(work)}
    initial = {j.account for j in jobs if j.at == 0}
    newcomers = [w for w, j in zip(waits, jobs) if j.account not in initial]
    return dict(p50=percentile(interactive, 50), p95=percentile(interactive, 95), elapsed=now,
                use=round(100 * sum(work.values()) / (slots * now), 2),
                bulk=max((w for w, j in zip(waits, jobs) if not j.interactive), default=0),
                work=dict(sorted(work.items())), max_wait=by_account,
                newcomers=(percentile(newcomers, 50), percentile(newcomers, 95), max(newcomers, default=None)),
                first_ready=min((starts[p] + j.seconds for p, j in enumerate(jobs) if j.frees), default=None))


if __name__ == "__main__":
    backlogs = set()
    for name, slots, jobs in scenarios():
        baseline = replay(slots, jobs)
        active = replay(slots, jobs, "on")
        print(name, "off", baseline)
        print(name, "on", active)
        print(name, "grace", replay(slots, jobs, "on", headroom=True))
        assert replay(slots, jobs, "report", headroom=True) == baseline
        if name.startswith("backlog-") or name == "full-wave-agents":
            assert active["bulk"] > 120
            assert active["newcomers"] == baseline["newcomers"], name
            backlogs.add(any(job.interactive for job in jobs))
        if name == "agents":
            assert not any(job.interactive for job in jobs)
            assert active["newcomers"] == baseline["newcomers"]
        assert active["work"] == baseline["work"]
        assert active["elapsed"] <= baseline["elapsed"]
        assert active["use"] >= baseline["use"]
    assert backlogs == {False, True}, "Exercise long waits with and without terminal priority"
