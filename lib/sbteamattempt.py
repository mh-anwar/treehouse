"""Versioned team work, interrupted launches and coordinator handoffs. See docs/team-attempt.md."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time

import sbteamplan

TYPES = ("attempt", "handoff")
STAGES = ("build", "test", "review", "integrate")
ROLES = ("builder", "tester", "reviewer", "integrator")
OPS = ("start", "takeover", "renew", "uncertain", "publish", "fail", "accept")
REVS = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
LABEL = re.compile(r"[a-z_][a-z0-9_-]{0,31}(?:/[A-Za-z0-9_.:-]{1,40})?")
LAUNCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,95}")
LEASE = 900


def current(k, stage="build"):
    if "_history" in k and isinstance(stage, str):
        history = k["_history"].get(stage)
        return history[-1] if history else None
    return next((a for a in reversed(k.get("attempts", ())) if a["stage"] == stage), None)


def published(k, stage="build"):
    a = current(k, stage)
    return a["commit"] if a and a["state"] in ("published", "accepted") else ""


def _matches(pattern, value):
    return isinstance(value, str) and bool(pattern.fullmatch(value))


def _branch(s):
    return (isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,199}", s)
            and ".." not in s and not s.startswith("refs/")
            and all(p and not p.startswith(".") and not p.endswith((".", ".lock")) for p in s.split("/")))


def _number(n):
    return type(n) is int and 0 < n < 2**63


def _timestamp(n):
    return type(n) in (int, float) and 0 <= n < 2**53


def _who(e):
    user, label = e.get("by"), e.get("as", "")
    if not isinstance(user, str) or not isinstance(label, str):
        return ""
    return user + ("/" + label if label else "")


def _task(state, e):
    return state["tasks"].get(e["task"]) if _number(e.get("task")) else None


def _account(who):
    return (who or "").partition("/")[0]


def _coordinator(k, who):
    return _account(who) in (_account(k["by"]), _account(k["owner"]), k.get("coordinator"))


def _authorized(k, a, who):
    return _coordinator(k, who) or _account(who) == _account(a["who"])


def _unblock(k):
    if k["state"] == "blocked":
        k["state"] = "claimed" if k["owner"] else "open"
        k.pop("note", None)


def _generation(k, stage, gen):
    if "_history" in k and isinstance(stage, str):
        history = k["_history"].get(stage, ())
        return history[gen - 1] if _number(gen) and gen <= len(history) else None
    return next((a for a in k.get("attempts", ()) if a["stage"] == stage and a["gen"] == gen), None)


def _inputs_match(k, a):
    if a["stage"] not in ("review", "integrate"):
        return True
    return (a["inputs"] == {s: published(k, s) for s in ("build", "test") if published(k, s)}
            and a["generations"] == _generations(k))


def _generations(k):
    return {s: a["gen"] for s in ("build", "test") if (a := current(k, s))}


def _validate(k, e):
    op, stage, gen = e.get("op"), e.get("stage"), e.get("gen")
    who, commit = _who(e), e.get("commit", "")
    if not k or op not in OPS or stage not in STAGES or not _number(gen) or not _matches(LABEL, who):
        return "Check the task, stage, participant and generation."
    if commit != "" and not _matches(REVS, commit):
        return "Use a full commit id."
    a = current(k, stage)
    if e.get("late"):
        old = _generation(k, stage, gen)
        if not old or not _authorized(k, old, who) or not commit:
            return "That result does not belong to a replaced worker."
        return
    if k["state"] == "done":
        return "This task is already done."
    if op in ("start", "takeover"):
        if gen != (a["gen"] + 1 if a else 1):
            return "The generation changed. Read the board again."
        if op == "start" and a:
            return "This stage already has an attempt. Check its status before taking over."
        if op == "takeover":
            if not a or not _authorized(k, a, who):
                return "Only the worker, task owner or task creator can take over."
            if a["state"] in ("published", "accepted"):
                if _inputs_match(k, a):
                    return "This result was already published. Check it before replacing it."
            elif e.get("child") in ("running", "unknown") or (
                    a["state"] != "failed" and e.get("child") not in ("failed", "not-started")):
                return "Check the worker first. A missed update does not prove it stopped."
        if stage == "build" and not a and k["owner"] and not _coordinator(k, who):
            return "Ask the task owner to start the build."
        role = ROLES[STAGES.index(stage)]
        if not _matches(LABEL, e.get("worker", who)) or e.get("role", role) != role:
            return "Choose a worker and role."
        if not _matches(LAUNCH, e.get("launch")) or not _matches(REVS, e.get("base")) or not _branch(e.get("out")):
            return "Use a short launch id, a full base commit and a relative branch name."
        inputs = e.get("inputs", {})
        if not isinstance(inputs, dict) or not all(s in STAGES and _matches(REVS, r) for s, r in inputs.items()):
            return "Use full input revisions."
    else:
        if not a or a["gen"] != gen or e.get("launch", a["launch"]) != a["launch"]:
            return "This generation is no longer current."
        if _account(who) != _account(a["who"]) and not (op in ("fail", "uncertain", "accept", "publish")
                                                        and _coordinator(k, who)):
            return "Only the current worker can do that."
        if op in ("publish", "accept") and not _inputs_match(k, a):
            return "The input revisions changed. Start a fresh review or integration."
        if op == "accept":
            if a["state"] != "published" or not commit or commit != a["commit"]:
                return "Verify the current published revision before accepting it."
        elif op == "fail" and a["state"] == "published":
            if commit != a["commit"]:
                return "Name the published revision that failed verification."
        elif a["state"] not in ("running", "uncertain") and not (op == "publish" and a["state"] == "failed"):
            return "This attempt has ended."
        if op == "publish" and a.get("rejected") and commit == a["commit"]:
            return "Start a new generation for the correction."
        if op == "publish" and stage == "build" and commit == a["base"]:
            return "The base commit is not a build result."
        if op == "publish" and not commit:
            return "Name the published commit."
    if (op == "fail" and a["state"] != "published" and _account(who) != _account(a["who"])
            and e.get("child") not in ("failed", "not-started")):
        return "Confirm that the worker failed or never started."
    if op == "fail" and e.get("child") in ("unknown", "running"):
        return "Keep the claim until the worker has stopped."
    if op in ("start", "takeover", "renew"):
        if not _number(e.get("ttl", LEASE)) or e.get("ttl", LEASE) > 86400:
            return "Choose a lease between 1 and 86400 seconds."


def _apply(k, e):
    op, stage, ts = e["op"], e["stage"], e["ts"]
    a = current(k, stage)
    if e.get("late"):
        old = _generation(k, stage, e["gen"])
        old.setdefault("late", []).append(e["commit"])
        return
    if op in ("start", "takeover"):
        if a:
            _unblock(k)
            a["state"] = "superseded"
        worker = e.get("worker", _who(e))
        if stage == "build" and (not k["owner"] or (a and k["owner"] == a["who"])):
            k.update(owner=worker, state="claimed")
        a = dict(stage=stage, role=e.get("role", ROLES[STAGES.index(stage)]), gen=e["gen"], who=worker,
                 launch=e["launch"], base=e["base"], out=e["out"], inputs=e.get("inputs", {}),
                 started=ts, commit="", start_id=e["id"], caller=e["by"])
        if stage in ("review", "integrate"):
            a["generations"] = _generations(k)
        k.setdefault("attempts", []).append(a)
        # Generations are consecutive within each stage. Index them only while replaying.
        k.setdefault("_history", {}).setdefault(stage, []).append(a)
    if op == "fail" and a["state"] == "published":
        a["rejected"] = True
    if op == "publish":
        a.pop("rejected", None)
        # The worker may have pushed a previously reported local commit and retried.
        if "late" in a:
            a["late"] = [c for c in a["late"] if c != e["commit"]]
        if _matches(LAUNCH, e.get("recovered_launch")):
            a["recovered_launch"] = e["recovered_launch"]
            a["recovered_id"] = e["id"]
            a["recovered_caller"] = e["by"]
            a["recovered_worker"] = e.get("recovered_worker", _who(e))
            a["recovered_base"] = e.get("recovered_base", a["base"])
    if op in ("start", "takeover", "renew"):
        a.update(state="running", until=ts + e.get("ttl", LEASE))
    else:
        a["state"] = {"publish": "published", "fail": "failed", "uncertain": "uncertain", "accept": "accepted"}[op]
    if e.get("commit"):
        if a["commit"] and a["commit"] != e["commit"] and a["commit"] != a["base"]:
            a.setdefault("late", []).append(a["commit"])
        a["commit"] = e["commit"]
    a.update(last=ts, event=e["id"])
    k["last"] = ts


def expire(state, now):
    """Expiry is a view of the board, never a new claim."""
    for k in state["tasks"].values():
        k.pop("_history", None)
        for a in k.get("attempts", ()):
            if "late" in a:
                a["late"] = list(dict.fromkeys(a["late"]))
            if a["state"] == "running" and a["until"] <= now:
                a["state"] = "uncertain"


def fold(state, ev):
    t = ev.get("type")
    if t == "done" and "resolution" in ev:
        # The board already checked this event before marking the task done.
        k = _task(state, ev)
        if not k or k["state"] != "done" or _close_error(k, ev) or not _timestamp(ev.get("ts")) or "id" not in ev:
            return
        k["resolution"] = ev
        build = current(k)
        if ev["resolution"] == "finished":
            k["accepted"] = ev["tip"]
            build.update(state="accepted", last=ev["ts"], event=ev["id"])
        else:
            build.update(state="superseded", last=ev["ts"], event=ev["id"])
        for stage in STAGES[1:]:
            a = current(k, stage)
            if a and a["state"] in ("running", "uncertain"):
                a.update(state="superseded", last=ev["ts"], event=ev["id"])
        return
    if t not in TYPES or "id" not in ev or not _timestamp(ev.get("ts")):
        return
    k = _task(state, ev)
    if t == "attempt":
        if not _validate(k, ev):
            _apply(k, ev)
    elif not _handoff_error(state, ev):
        _handoff_fold(state, ev)


def _dependencies(state, k):
    blockers = getattr(sbteamplan, "blockers", None)
    if blockers:
        return blockers(state, k)
    return [{"task": i} for i in k.get("plan", {}).get("needs", [])
            if state["tasks"].get(i, {}).get("state") != "done"]


def _close_error(k, e):
    a = current(k) if k else None
    if not a or not _number(e.get("gen")) or a["gen"] != e["gen"] or e.get("stage") != "build":
        return "Give the current build generation with --gen."
    if not _matches(LABEL, _who(e)) or not _coordinator(k, _who(e)):
        return "Only the task creator, owner or coordinator account can close this task."
    if e.get("resolution") == "cancelled":
        import sbmsg
        reason = e.get("reason")
        if (not isinstance(reason, str) or not reason.strip() or len(reason) > 300 or not reason.isprintable()
                or sbmsg.mask(reason)[1] or re.search(r"/home/|/root/|thread:delegated-task:", reason)):
            return "Give a short public reason for cancelling with --reason."
    elif e.get("resolution") == "finished":
        if not published(k) or e.get("commit") != published(k):
            return "Finish with the published commit of the current build."
        if not _branch(e.get("target")) or e["target"] == a["out"] or not _matches(REVS, e.get("tip")):
            return "Check the target branch. It must be separate from the build output."
    else:
        return "Finish or cancel the current build."


def check(state, ev):
    t = ev.get("type")
    k = _task(state, ev)
    if t == "handoff":
        return _handoff_error(state, ev)
    if t == "attempt":
        error = _validate(k, ev)
        if error:
            return error
        if ev["op"] in ("start", "takeover"):
            # Use the same deadline, lock and dependency rules for every stage.
            if getattr(sbteamplan, "blockers", None):
                reason = sbteamplan.check(state, dict(ev, type="claim"))
                if reason:
                    return reason
            elif state.get("freeze") or _dependencies(state, k):
                return "New work is paused or the task still has unmet dependencies."
            if k["state"] == "blocked" and ev["op"] != "takeover":
                return "Resolve the blocker before starting."
            for stage, rev in ev.get("inputs", {}).items():
                if published(k, stage) != rev:
                    return "The inputs changed. Read the board again."
        return
    if t == "done" and "resolution" in ev:
        if k and k["state"] == "done":
            return "This task is already done."
        if not _timestamp(ev.get("ts")):
            return "Check the completion time."
        return _close_error(k, ev)
    if t in ("claim", "done", "release") and k and k.get("attempts"):
        if t in ("done", "release") and (current(k) or "gen" in ev or (
                k["owner"] != _who(ev) and any(a["who"] == _who(ev) for a in k["attempts"]))):
            return "This task has managed work. Use box team attempt finish or cancel with the current build generation."
        if t == "claim" and current(k) and k["owner"] != _who(ev):
            return "This build has a worker. Check its attempt before taking over."


def _git(repo, *args):
    # No ambient checkout, user aliases, replacements or lazy fetches.
    env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1", "LC_ALL": "C"}
    try:
        if os.path.islink(repo):
            raise ValueError("Check the team repository before retrying.")
        p = subprocess.run(["git", "--git-dir=" + repo, "-c", "safe.directory=" + os.path.abspath(repo),
                            *args], env=env, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        raise ValueError("The team repository is unavailable. Try again later.") from None
    return p.returncode, p.stdout.strip()


def _exists(repo, ref):
    status, _ = _git(repo, "show-ref", "--exists", ref)
    if status not in (0, 2):
        raise ValueError("The team repository is unavailable. Check it before retrying.")
    return status == 0


def _tip(repo, branch):
    ref = "refs/heads/" + branch
    if _exists(repo, ref):
        code, raw = _git(repo, "show-ref", "--verify", "--hash", "--", ref)
        tip = raw.decode("ascii", "replace")
        if code or not _matches(REVS, tip) or _git(repo, "cat-file", "-t", tip) != (0, b"commit"):
            raise ValueError("Check the branch before retrying.")
        return tip
    return ""


def _contains(repo, tip, commit):
    return tip == commit or _git(repo, "merge-base", "--is-ancestor", commit, tip)[0] == 0


def _probe(repo, a, commit="", tip=None):
    """A branch tip wins over a checkpoint. Only search other refs if the branch has no result."""
    if tip is None:
        tip = _tip(repo, a["out"])
    base = a["base"] if a["stage"] == "build" else ""
    if tip and tip != base:
        return tip
    for candidate in dict.fromkeys((commit, a.get("commit"))):
        if not candidate or candidate == base or (a.get("rejected") and candidate == a["commit"]):
            continue
        status, kind = _git(repo, "cat-file", "-t", candidate)
        if status == 0 and kind == b"commit":
            code, refs = _git(repo, "for-each-ref", "--count=1", "--format=%(objectname)",
                              "--contains=" + candidate, "refs/heads", "refs/tags")
            if code:
                raise ValueError("The team repository could not confirm the commit.")
            if refs:
                return candidate
    return ""


def _launch(state, k, e, repo):
    stage, gen, who = e.get("stage"), e.get("gen"), _who(e)
    a = current(k, stage)
    if not _matches(LAUNCH, e.get("launch")):
        raise ValueError("Give a short, stable launch id.")
    for task in state["tasks"].values():
        for old in task.get("attempts", ()):
            if e["launch"] in (old["launch"], old.get("recovered_launch")):
                recovered = e["launch"] != old["launch"]
                prefix = "recovered_" if recovered else ""
                worker = old["recovered_worker"] if recovered else old["who"]
                requested = ("takeover" if recovered or old["gen"] > 1 else "start")
                if (task is not k or old["stage"] != stage or e["op"] != requested
                        or old[prefix + "caller"] != e["by"] or e.get("worker", who) != worker
                        or e.get("base", old[prefix + "base"]) != old[prefix + "base"]
                        or (not recovered and e.get("out", old["out"]) != old["out"])):
                    raise ValueError("That launch id belongs to a different request.")
                return old["recovered_id"] if recovered else old["start_id"]
    if e["op"] == "takeover":
        if not a or not _number(gen) or gen != a["gen"] or not _authorized(k, a, who):
            raise ValueError("Only the current worker, task owner or task creator can replace this generation.")
        outdated = a["state"] in ("accepted", "published") and not _inputs_match(k, a)
        if a["state"] == "accepted" and not outdated:
            raise ValueError("This result was already accepted.")
        commit = e.pop("commit", "")
        if commit and not _matches(REVS, commit):
            raise ValueError("Use a full commit id.")
        found = _probe(repo, a, commit)
        if found and not outdated and not (a.get("rejected") and found == a["commit"]):
            if a["state"] == "published" and not _contains(repo, found, a["commit"]):
                raise ValueError("The output branch moved. Check the original published commit.")
            if a["state"] == "published":
                return a["event"]
            if not _matches(LABEL, e.get("worker", who)) or not _matches(REVS, e.get("base", a["base"])):
                raise ValueError("Check the proposed worker and base commit.")
            e.update(recovered_worker=e.get("worker", who), recovered_base=e.get("base", a["base"]))
            # Discard proposed replacement fields. This is the original worker's result.
            for key in ("base", "worker", "out", "role", "ttl", "child"):
                e.pop(key, None)
            e.update(op="publish", recovered_launch=e["launch"], launch=a["launch"], commit=found)
            return
        e.setdefault("base", a["base"])
        e.setdefault("role", a["role"])
    e["gen"] = a["gen"] + 1 if a else 1
    e.setdefault("out", f"team/{k['id']}/{stage}/{e['gen']}")
    if not _branch(e["out"]):
        raise ValueError("Choose a new relative branch name.")
    ref = "refs/heads/" + e["out"]
    if _exists(repo, ref) or _git(repo, "symbolic-ref", "--quiet", "HEAD") == (0, ref.encode()):
        raise ValueError("Choose a new output branch separate from the default branch.")
    if any(old["out"] == e["out"] for task in state["tasks"].values() for old in task.get("attempts", ())):
        raise ValueError("Use a new output branch for each attempt.")
    if stage in ("review", "integrate"):
        if not published(k) or current(k, "test") and not published(k, "test"):
            raise ValueError("Wait for the build and any independent tests to be published.")
        e["inputs"] = {s: published(k, s) for s in ("build", "test") if published(k, s)}


def late_error(e):
    if e.get("branch_tip"):
        tip = e["branch_tip"]
        return (f"The branch {e['out']} is at {tip}, not at {e['commit']}. "
                f"Push your commit and try again, or publish {tip}.")
    return "The result was already decided or replaced. The late commit is recorded for inspection."


def _close(k, e, repo, project):
    if e.get("resolution") == "finished":
        if not project and not e.get("target"):
            code, ref = _git(repo, "symbolic-ref", "--quiet", "HEAD")
            if code or not ref.startswith(b"refs/heads/"):
                raise ValueError("Name the target branch with --target.")
            e["target"] = ref.removeprefix(b"refs/heads/").decode("ascii", "replace")
        target = e.get("target")
        if not _branch(target):
            raise ValueError("Check the target branch name.")
        if project:
            repo, tip = project
        else:
            tip = _tip(repo, target)
        e.setdefault("commit", published(k))
        e.update(tip=tip, project=bool(project))
    error = _close_error(k, e)
    if error:
        raise ValueError(error)
    previous = k.get("resolution")
    if previous and all(previous.get(key) == e.get(key) for key in ("resolution", "reason", "target", "project")):
        return previous["id"]
    if e["resolution"] == "finished":
        if not _contains(repo, tip, e["commit"]):
            raise ValueError(f"The published commit is not on {target}. Check the target before finishing.")
        e["text"] = f"Finished on {target} with {e['commit'][:12]}."
    else:
        e["text"] = "Cancelled. " + e["reason"]


def prepare(state, e, repo, now, project=None):
    """Under flock, fill in the event or return the id of an event that already counts."""
    k = _task(state, e)
    if e["type"] == "handoff":
        e["ts"] = now
        return _prepare_handoff(state, e)
    if not k or e["type"] not in ("attempt", "done", "release"):
        return
    if e["type"] == "done" and "resolution" in e:
        e["ts"] = now
        return _close(k, e, repo, project)
    stage, op, who = e.get("stage", "build"), e.get("op"), _who(e)
    a = current(k, stage)
    gen = e.get("gen")
    if e["type"] == "attempt" and op in ("start", "takeover"):
        e["ts"] = now
        return _launch(state, k, e, repo)
    if a and _number(gen):
        old = _generation(k, stage, gen)
        different = (old is a and op == "publish" and e.get("commit") != a["commit"]
                     and (a["state"] in ("published", "accepted") or not _inputs_match(k, a)))
        if old and (old is not a or different) and _authorized(k, old, who) and _matches(REVS, e.get("commit")):
            if e["commit"] in old.get("late", ()):
                raise ValueError("The late commit is already recorded for inspection.")
            commit = e["commit"]
            e.clear()
            user, _, label = who.partition("/")
            e.update(type="attempt", by=user, task=k["id"], stage=stage, gen=gen, op="publish",
                     launch=old["launch"], late=True, commit=commit)
            if label:
                e["as"] = label
        elif e["type"] == "attempt" and gen == a["gen"] and e.get("launch", a["launch"]) == a["launch"]:
            e.setdefault("launch", a["launch"])
            if _authorized(k, a, who):
                if op in ("publish", "accept") and a["commit"] == e.get("commit") and (
                        a["state"] == "accepted" or op == "publish" and a["state"] == "published"):
                    return a["event"]
                if op == "fail" and a["state"] == "failed" and e.get("commit", a["commit"]) == a["commit"]:
                    return a["event"]
            if op == "publish" and _matches(REVS, e.get("commit")):
                if stage == "build" and e["commit"] == a["base"]:
                    raise ValueError("The base commit is not a build result.")
                tip = _tip(repo, a["out"])
                found = _probe(repo, a, e["commit"], tip)
                if not found:
                    raise ValueError("Push that commit to the team repository before publishing.")
                if found != e["commit"]:
                    if found != tip:
                        raise ValueError("Push that commit to the output branch before publishing.")
                    e.update(late=True, out=a["out"], branch_tip=tip)
                    if e["commit"] in a.get("late", ()):
                        raise ValueError(late_error(e))
    if e["type"] == "attempt":
        e["ts"] = now


def _status(k, a, repo, tips):
    state = a["state"]
    if not _inputs_match(k, a):
        return "uncertain", "The inputs changed. Check the worker and repeat this stage on the new revisions.", ""
    try:
        if tips is None:
            raise ValueError
        found = _probe(repo, a, tip=tips.get(a["out"], ""))
        if state == "published" and found and found != a["commit"] and _contains(repo, found, a["commit"]):
            return "verify", "The branch has newer work. Verify the original published commit.", a["commit"]
    except ValueError:
        return "uncertain", "Check the team repository before deciding whether to retry.", ""
    if state == "published" and found != a["commit"]:
        return "uncertain", "The published commit is missing. Check the branch before continuing.", a["commit"]
    if found and not (a.get("rejected") and found == a["commit"]):
        if state == "published":
            return "verify", "Verify this published commit. Do not launch another worker.", found
        return "verify", "Record the existing commit with publish, then verify it.", found
    if state == "failed":
        return "retryable", "Take over with a new launch id and the current generation.", ""
    if a["stage"] == "review" and state == "running" and k.get("review"):
        return "waiting", f"Resume the recorded step from box team review status {k['id']}.", ""
    if state == "running":
        return "waiting", "Wait for the worker or renew its claim.", ""
    return "uncertain", "Check the worker and its branch. Confirm failure before taking over.", ""


def _tips(repo):
    """Read all output branches in one Git call, including branches of replaced workers."""
    try:
        code, data = _git(repo, "for-each-ref", "--format=%(objectname) %(objecttype) %(refname:strip=2)", "refs/heads")
    except ValueError:
        return None
    if code:
        return None
    tips = {}
    for line in data.decode("ascii", "replace").splitlines():
        fields = line.split(" ", 2)
        if len(fields) == 3 and fields[1] == "commit" and _matches(REVS, fields[0]):
            tips[fields[2]] = fields[0]
    return tips


def _report(state, repo):
    rows, late = [], []
    tips = _tips(repo)
    for k in state["tasks"].values():
        for a in k.get("attempts", ()):
            commits = dict.fromkeys(a.get("late", ()))
            tip = tips.get(a["out"]) if tips else None
            if a["state"] == "superseded" and a["commit"]:
                commits[a["commit"]] = None
            if (tip and tip != a["base"] and (a["state"] == "superseded"
                    or a["state"] in ("accepted", "published") and tip != a["commit"])):
                commits[tip] = None
            late.extend(dict(task=k["id"], stage=a["stage"], gen=a["gen"], out=a["out"], commit=c)
                        for c in commits)
        if k["state"] == "done":
            continue
        for stage in STAGES:
            a = current(k, stage)
            if a and (a["state"] != "accepted" or not _inputs_match(k, a)):
                status, action, found = _status(k, a, repo, tips)
                rows.append(dict(task=k["id"], stage=stage, gen=a["gen"], who=a["who"], launch=a["launch"],
                                 out=a["out"], status=status, next=action, commit=found))
    return rows, late


# Decision ids identify coordination outcomes. Conversations never enter the log.
ANSWERS = ("approved", "declined", "revise", "pause")
ACTIONS = ("check", "verify", "dispatch", "decide", "wait")


def _key(e):
    return f"{e['task']}/{e['role']}/{e['gen']}/{e['decision']}"


def _pending(state):
    return [d for d in state.get("requests", {}).values() if not d.get("received")]


def _decisions(state):
    return [{f: d[f] for f in ("task", "role", "gen", "decision", "recipient")} for d in _pending(state)]


def _snapshot(state, action):
    tasks, providers = [], {}
    outstanding = {i: k for i, k in state["tasks"].items() if k["state"] != "done"}
    for i, k in outstanding.items():
        for name in k.get("plan", {}).get("provides", ()):
            providers.setdefault(name, []).append(i)
    for i, k in outstanding.items():
        plan = k.get("plan", {})
        waiting = {j for j in plan.get("needs", ()) if j in outstanding}
        for name in plan.get("requires", ()):
            waiting.update(providers.get(name, ()))
        waiting.discard(i)
        attempts = [{f: a[f] for f in ("stage", "role", "gen", "base", "commit", "state")}
                    for s in STAGES if (a := current(k, s))]
        tasks.append(dict(task=k["id"], needs=sorted(waiting), attempts=attempts))
    return dict(outstanding=tasks, decisions=_decisions(state), next=action)


def _handoff_error(state, e):
    op, who = e.get("op"), _who(e)
    if not _matches(LABEL, who):
        return "Check the participant."
    if op in ("transfer", "unblock"):
        k = _task(state, e)
        if not k or not _coordinator(k, who):
            return "Only the task creator, owner or coordinator account can do that."
        if op == "transfer" and (not _matches(LABEL, e.get("recipient")) or "/" in e["recipient"]):
            return "Name the new coordinator account."
        return
    if op == "save":
        if e.get("next") not in ACTIONS:
            return "Choose the next action."
        return
    k = _task(state, e)
    if not k or not _number(e.get("gen")) or not _number(e.get("decision")) or e.get("role") not in ROLES:
        return "Name the task, role, generation and decision number."
    d = state.get("requests", {}).get(_key(e))
    if op == "ask":
        a = current(k, e.get("stage"))
        if d or not a or a["gen"] != e["gen"] or a["role"] != e["role"] or not _authorized(k, a, who):
            return "Ask as a participant in the current attempt with a new decision number."
    elif not d or d.get("received"):
        return "There is no pending request for this decision."
    elif op == "reply":
        if who in (d["asked_by"], d["recipient"]):
            return "Ask another participant to answer this decision."
        if d.get("answer") or e.get("answer") not in ANSWERS:
            return "Choose one answer for this decision."
    elif who != d["recipient"]:
        return "Only the recipient can collect or redirect this reply."
    elif op == "redirect":
        if not _matches(LABEL, e.get("recipient")) or "/" not in e["recipient"]:
            return "Name the new participant as account/label."
    elif op != "receive" or not d.get("answer"):
        return "Wait for an answer."


def _handoff_fold(state, e):
    op = e["op"]
    if op == "save":
        state["handoffs"] = [dict(id=e["id"], next=e["next"])]
        return
    if op in ("transfer", "unblock"):
        k = _task(state, e)
        if op == "transfer":
            k["coordinator"] = e["recipient"]
        else:
            _unblock(k)
        return
    requests = state.setdefault("requests", {})
    key = _key(e)
    if op == "ask":
        requests[key] = dict(task=e["task"], role=e["role"], gen=e["gen"], decision=e["decision"],
                             recipient=_who(e), asked_by=_who(e), request=e["id"])
    elif op == "reply":
        requests[key].update(answer=e["answer"], answered_by=_who(e), reply=e["id"])
    elif op == "redirect":
        requests[key].update(recipient=e["recipient"], redirected=e["id"])
    else:
        requests[key]["received"] = e["id"]


def _prepare_handoff(state, e):
    op = e.get("op")
    if op in ("save", "transfer", "unblock"):
        return
    if not _number(e.get("task")) or not _number(e.get("gen")) or not _number(e.get("decision")):
        return
    a = _generation(_task(state, e) or {}, e.get("stage"), e["gen"])
    if not a:
        raise ValueError("Check the task, stage and generation.")
    e["role"] = a["role"]
    d = state.get("requests", {}).get(_key(e))
    if d:
        if op == "ask" and d["recipient"] == _who(e) and not d.get("redirected"):
            return d["request"]
        if op == "reply" and d.get("answer") == e.get("answer") and d.get("answered_by") == _who(e):
            return d["reply"]
        if op == "receive" and d["recipient"] == _who(e) and d.get("answer"):
            if d.get("received"):
                return d["reply"]
            e["reply"] = d["reply"]


def _route(ctx, e):
    # Only the originating thread may collect as this participant, even if a label is reused.
    key = json.dumps([ctx.who, e["task"], e["stage"], e["gen"], e["decision"]]).encode()
    path = ctx.private("decision-" + hashlib.sha256(key).hexdigest())
    # An older client could leave an empty file before the request reached the board.
    if os.path.isfile(path) and os.path.getsize(path) == 0:
        return path + ".retry"
    return path


def _decision(a, ctx):
    e = dict(type="handoff", op=a.op, task=a.id, stage=a.stage, gen=a.gen, decision=a.decision)
    if a.op == "reply":
        e["answer"] = a.answer
    elif a.op == "redirect":
        e["recipient"] = a.recipient
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    if thread and thread in (a.recipient or ""):
        raise ValueError("Use a public label for the recipient.")
    if a.op == "ask":
        if not all(_number(i) for i in (a.id, a.gen, a.decision)):
            raise ValueError("Name the task, generation and decision number.")
        path = _route(ctx, e)
        e["role"] = ROLES[STAGES.index(a.stage)]
        if _key(e) in ctx.state().get("requests", {}) and not os.path.exists(path):
            raise ValueError("Return to the participant who asked for this decision.")
        # Link a complete file once. A racing thread can neither see half a file nor replace a route.
        with tempfile.NamedTemporaryFile(mode="w", dir=ctx.private()) as tmp:
            json.dump(thread, tmp)
            tmp.flush()
            try:
                os.link(tmp.name, path)
            except FileExistsError:
                with open(path) as f:
                    if json.load(f) != thread:
                        raise ValueError("This decision belongs to another thread.") from None
    if a.op in ("receive", "redirect"):
        state = ctx.state()
        attempt = _generation(_task(state, e) or {}, a.stage, a.gen)
        if not attempt:
            raise ValueError("Check the task, stage and generation.")
        e["role"] = attempt["role"]
        d = state.get("requests", {}).get(_key(e))
        if not d or d["recipient"] != ctx.who:
            raise ValueError("Only the recipient can collect or redirect this reply.")
        if not d.get("redirected"):
            try:
                with open(_route(ctx, e)) as f:
                    if json.load(f) != thread:
                        raise ValueError("This decision belongs to another thread.")
            except FileNotFoundError:
                raise ValueError("Return to the account and machine that asked for this decision.") from None
    event = ctx.append(e)
    if a.op == "receive":
        by = _who(event)
        ctx.out(dict(ok=True, decision=a.decision, answer=event["answer"], answered_by=by),
                f"Decision {a.decision} was {event['answer']} by {by}.")
    else:
        ctx.out(dict(ok=True, id=event["id"]), f"Decision {a.decision} recorded.")


def arguments(sub, commands):
    def parser(name):
        p = sub.add_parser(name)
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
        return p

    p = parser("attempt")
    p.add_argument("op", choices=(*OPS[:-1], "show", "finish", "cancel"))
    p.add_argument("id", type=int)
    p.add_argument("--stage", choices=STAGES, default="build")
    p.add_argument("--role", choices=ROLES)
    p.add_argument("--gen", type=int)
    p.add_argument("--launch")
    p.add_argument("--base")
    p.add_argument("--commit")
    p.add_argument("--out")
    p.add_argument("--target", help="branch to check before finishing, by default the repository's default branch")
    p.add_argument("--repo", help="project checkout or remote to check instead of the team repository")
    p.add_argument("--reason", help="public reason for cancelling")
    p.add_argument("--worker")
    p.add_argument("--ttl", type=int, help="seconds before checking on a quiet worker")
    p.add_argument("--child", choices=("failed", "not-started", "unknown", "running"))
    parser("recover")
    p = parser("handoff")
    p.add_argument("op", choices=("save", "show", "transfer", "unblock", "ask", "reply", "redirect", "receive"))
    p.add_argument("id", nargs="?", type=int)
    p.add_argument("--next", choices=ACTIONS, default="check")
    p.add_argument("--stage", choices=STAGES, default="build")
    p.add_argument("--gen", type=int)
    p.add_argument("--decision", type=int)
    p.add_argument("--answer", choices=ANSWERS)
    p.add_argument("--recipient")


def fields(a, ctx):
    return {}


def _read(ctx):
    state = ctx.state()
    expire(state, time.time())
    return state


def _attempt(a, ctx):
    gen = a.gen
    if a.op in ("finish", "cancel"):
        ev = dict(type="done", task=a.id, gen=gen, stage=a.stage)
        if a.op == "finish":
            if a.target is not None and not _branch(a.target):
                raise ValueError("Check the target branch name.")
            ev.update(resolution="finished", target=a.target)
            if a.commit is not None:
                ev["commit"] = a.commit
        else:
            ev.update(resolution="cancelled", reason=a.reason)
        thread = os.environ.get("T3CODE_THREAD_ID")
        if thread and any(thread in (value or "") for value in (a.reason, a.target)):
            raise ValueError("Keep the thread id private.")
        stored = ctx.append(ev, repo=a.repo if a.op == "finish" else None)
        ctx.out(dict(ok=True, event=stored), f"#{a.id} {stored['text']}")
        return
    if a.op != "show":
        ev = dict(type="attempt", op=a.op, task=a.id, stage=a.stage)
        extras = {"start": ("base", "out", "role", "worker", "ttl"),
                  "takeover": ("base", "out", "role", "worker", "ttl", "child"),
                  "renew": ("ttl",), "fail": ("child",)}
        for key in ("gen", "launch", "commit", *extras.get(a.op, ())):
            value = getattr(a, key)
            if value is not None:
                ev[key] = value
        thread = os.environ.get("T3CODE_THREAD_ID")
        if thread and any(thread in ev.get(key, "") for key in ("launch", "out", "worker")):
            raise ValueError("Use a public label and launch id. Keep the thread id private.")
        stored = ctx.append(ev)
        gen = stored["gen"]
    k = _read(ctx)["tasks"].get(a.id)
    if not k:
        raise ValueError("Check the task number.")
    history = [x for x in k.get("attempts", ()) if x["stage"] == a.stage]
    attempt = _generation(k, a.stage, gen) if gen is not None else current(k, a.stage)
    if not attempt:
        raise ValueError("No matching attempt. Check the stage and generation.")
    result = dict(ok=True, task=a.id, attempt=attempt)
    if a.op in ("start", "takeover"):
        result["replayed"] = stored.get("replayed", False)
    if a.op == "show":
        result["attempts"] = history
    lines = [f"#{a.id} {a.stage} generation {x['gen']} ({x['who']}) {x['state']} {x['out']} {x['commit']}".strip()
             + "".join(f"\nLate commit {r}" for r in x.get("late", ())) for x in
             (history if a.op == "show" and gen is None else [attempt])]
    if result.get("replayed"):
        lines.insert(0, "This launch was already recorded. Do not start a second worker.")
    ctx.out(result, "\n".join(lines))


def run(a, ctx):
    if a.cmd not in ("attempt", "handoff", "recover"):
        return
    try:
        if ctx.label and ctx.label == os.environ.get("T3CODE_THREAD_ID"):
            raise ValueError("Use a public label for the board.")
        if a.cmd == "attempt":
            _attempt(a, ctx)
        elif a.cmd == "recover":
            state = _read(ctx)
            rows, late = _report(state, ctx.repo)
            conflicts = [{f: e[f] for f in ("id", "type", "task", "by", "as", "text") if f in e}
                         for e in state.get("conflicts", ())]
            pending = _pending(state)
            lines = [f"#{r['task']} {r['stage']} {r['status']}. {r['next']} {r['commit']}".strip() for r in rows]
            lines += [f"#{d['task']} decision {d['decision']} waits for " +
                      (d["recipient"] if d.get("answer") else "an answer") + "." for d in pending]
            lines += [f"#{r['task']} earlier {r['stage']} result for inspection only. {r['commit']}" for r in late]
            lines += [f"#{e['task']} conflicting {e['type']} at event {e['id']}. Check the result with the teammate."
                      for e in conflicts]
            ctx.out(dict(ok=True, rows=rows, decisions=_decisions(state), late=late, conflicts=conflicts),
                    "\n".join(lines) or "Nothing needs recovery.")
        elif a.op in ("transfer", "unblock"):
            ev = dict(type="handoff", op=a.op, task=a.id)
            if a.op == "transfer":
                if a.recipient and a.recipient == os.environ.get("T3CODE_THREAD_ID"):
                    raise ValueError("Use the coordinator account name.")
                ev["recipient"] = a.recipient
            stored = ctx.append(ev)
            ctx.out(dict(ok=True, event=stored), f"Task #{a.id} updated.")
        elif a.op == "save":
            saved = ctx.append(dict(type="handoff", op="save", next=a.next))
            saved.update(_snapshot(ctx.state(saved["id"]), a.next))
            ctx.out(dict(ok=True, saved=saved), f"Saved the handoff at event {saved['id']}.")
        elif a.op == "show":
            state = _read(ctx)
            saved = (state.get("handoffs") or [None])[-1]
            if saved:
                saved.update(_snapshot(ctx.state(saved["id"]), saved["next"]))
            live = _snapshot(state, saved["next"] if saved else "check")
            lines = [f"Next action is {live['next']}. Read the current board before starting work."]
            lines += [f"#{k['task']} waits for {k['needs']}." if k["needs"] else f"#{k['task']} is outstanding."
                      for k in live["outstanding"]]
            lines += [f"#{d['task']} decision {d['decision']} for {d['recipient']}." for d in live["decisions"]]
            ctx.out(dict(ok=True, saved=saved, current=live), "\n".join(lines))
        else:
            _decision(a, ctx)
    except json.JSONDecodeError:
        msg = "Check the private decision route before collecting this reply."
        ctx.out(dict(ok=False, error=msg), msg)
        return 1
    except (ValueError, OSError) as ex:
        msg = str(ex) if isinstance(ex, ValueError) else "Check access to the team and your private folder."
        ctx.out(dict(ok=False, error=msg), msg)
        return 1
    return 0
