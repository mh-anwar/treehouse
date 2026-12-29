"""The account's side of agent chat in Telegram (sbtgchat.py is the bot's): `box _portal t3-chat`, one JSON request on
stdin, one JSON answer. It runs as the person, against their own T3, through T3's own command line (`t3 thread`): the
agent, its sign-in and its bill are the ones T3 uses anyway.

  send      {text, thread?, project?}      start or continue a conversation -> {thread, title, project, run, after}
  wait      {thread, after, mine, asked}   up to WAIT_S for what happens next in it (below)
  open      {thread}                       continue one from the list: its last answer, and its turn if one runs
  threads, projects                        the newest ones, to choose from

`t3 thread send --wait` can't pick a turn up again after a restart, and `t3 thread show` costs a second of CPU per look.
So `wait` watches T3's database (read-only, as the rest of treehouse does) and only reads the answer with
`t3 thread show`. It keeps nothing: the bot passes `after`, the number of the last turn it knows about.
"""

import glob
import json
import os
import re
import sqlite3
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

import sbcommon as sb
from sbboxcore import CFG, HOME, ME, fed_ssh, me_box, projects_peers, user_env
from sbboxt3 import (
    T3_SKEW, listening, owner_t3_fresh, t3_ensure, t3_env, t3_error_line, t3_move, t3_ports)

WAIT_S = 600           # one `wait` at most; the bot asks again
WAKE_S = 150           # a T3 that has to start (its first start downloads it)
GRACE_S = 10           # an agent's own background work ends a moment before the turn it wakes appears
BACKGROUND_S = 6 * 3600  # how long after its last turn a conversation is still watched for background work
ENDED = ("completed", "failed", "cancelled", "interrupted", "rolled_back")
P = "orchestration_v2_projection_"
FREE = ("subscription", "proxy")  # sbrouterusage.detect_billing: nothing is paid per message
PAID_KINDS = ("apikey", "api_key", "bedrock", "vertex", "foundry")  # what T3 itself calls such a sign-in


class ChatError(Exception):
    """A finished sentence for the person."""


class VersionMismatch(ChatError):
    """The CLI refused to send to a server running a different version."""


def t3_chat(req):
    try:
        home = ((sb.registry().get("users") or {}).get(ME.pw_name) or {}).get("home_box")
        if home and home != me_box() and not req.get("here"):
            peers = projects_peers()
            if home in peers:
                return elsewhere(home, peers[home], req)
        if req.get("site"):  # the T3 OWNER_SITE_T3 names (checked by sharedbox-admin): port, home
            os.environ["T3CODE_HOME"] = os.path.join(req["site"][1], ".t3")
        op = {"send": chat_send, "wait": chat_wait, "open": chat_open, "threads": chat_threads,
              "projects": chat_projects}.get(req.get("op"))
        return dict(op(req), ok=True) if op else {"ok": False, "error": "unknown action"}
    except ChatError as ex:
        return {"ok": False, "error": str(ex)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "Your T3 took too long to answer. Look at /threads before you send it again."}
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        return {"ok": False, "error": "Couldn't reach your T3. Try again in a few minutes."}


def elsewhere(name, dest, req):
    """The person's T3 is on another machine: the same request there, as them."""
    r = fed_ssh(dest, "box _portal t3-chat", json.dumps(dict(req, here=True)), timeout=WAIT_S + WAKE_S + 120)
    if r.returncode == 255:
        raise ChatError(f"Your T3 is on {name}, and I can't reach {name} right now. Try again when it's back on.")
    try:
        got = json.loads((r.stdout.strip().splitlines() or [""])[-1])
    except ValueError:
        got = {}
    if not isinstance(got, dict) or not got or got.get("error") == "unknown action":
        raise ChatError(f"Your T3 is on {name}, and treehouse there can't do this yet. It updates by itself at night.")
    return got


# ---------- this account's T3 ----------

def base():
    return os.environ.get("T3CODE_HOME") or os.path.join(HOME, ".t3")


def rows(sql, *args):
    db = os.path.join(base(), "userdata", "statev2.sqlite")
    if not os.path.exists(db):
        return []
    con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=5)
    try:
        con.row_factory = sqlite3.Row
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def server():
    """T3's server-runtime.json when that server runs as this account, else {}."""
    rt = sb.read_json(os.path.join(base(), "userdata", "server-runtime.json"), {}) or {}
    try:
        return rt if os.stat(f"/proc/{int(rt['pid'])}").st_uid == ME.pw_uid else {}
    except (OSError, KeyError, TypeError, ValueError):
        return {}


def awake():
    rt = server()
    return bool(rt) and listening(rt.get("host") or "127.0.0.1", int(rt.get("port") or 0))


def wake(req):
    """T3 may be asleep: start it and wait until it answers."""
    if awake():
        return
    if req.get("site"):
        host = CFG.get("GATE_BACKEND_HOST") or "tailscale"
        host = (sb.tailscale_ip4() or "127.0.0.1") if host == "tailscale" else host
        try:  # its socket starts it
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://{host}:{int(req['site'][0])}/api/auth/session", timeout=60).close()
        except (OSError, urllib.error.URLError):
            pass
    else:
        owner_t3_fresh()
        if t3_ports() and sb.tailscale_ip4():
            t3_ensure(*t3_env(), quiet=True)
    end = time.time() + WAKE_S
    while not awake():
        if time.time() > end:
            raise ChatError("Your T3 isn't running and didn't start. Try again in a few minutes, or open T3 once.")
        time.sleep(1)


def t3(*args, text=None, again=True):
    """`t3 thread ... --json`; the message goes over stdin, never as an argument."""
    own = sorted(glob.glob(os.path.join(base(), "runtime/versions/*/t3")), key=os.path.getmtime) \
        if base() != os.path.join(HOME, ".t3") else []  # another T3 of theirs may run its own version
    r = subprocess.run([own[-1] if own else "t3", "thread", *args, "--json", "--base-dir", base()], env=user_env(),
                       input=text or "", capture_output=True, text=True, errors="replace", timeout=120, cwd=HOME)
    for line in reversed(r.stdout.strip().splitlines()):
        try:
            got = json.loads(line)
        except ValueError:
            continue
        if r.returncode == 0 and isinstance(got, dict):
            return got
    out = r.stderr + r.stdout
    if T3_SKEW in out or "matches the running server" in out:  # T3 was updated, its server still runs the older one
        why = t3_move(*t3_env()[::2]) if again and t3_ports() and not own else "Your T3 has to restart first. Open T3 once."
        if why:
            raise VersionMismatch(why)
        return t3(*args, text=text, again=False)
    raise ChatError("T3 didn't take it: " + re.sub(r"Thread \S+", "This agent session", t3_error_line(out)))


# ---------- what a message is billed to ----------

def billings():
    """{provider instance: subscription | proxy | api_key | unknown}, judged with the environment T3's server really has
    (a key there beats the sign-in on disk) and with what T3 itself found out about the sign-in."""
    import sbrouterusage
    env = {}
    try:
        with open(f"/proc/{int(server()['pid'])}/environ") as f:
            env = dict(kv.split("=", 1) for kv in f.read().split("\0") if "=" in kv)
    except (OSError, KeyError, ValueError):
        pass
    out = {}
    for sid, inst in sbrouterusage.provider_instances(env.get("HOME") or HOME, proc_env=env).items():
        kind = str(((status_of(sid).get("auth") or {}).get("type")) or "").lower()
        out[sid] = "api_key" if kind in PAID_KINDS else inst["billing"]
    return out


def status_of(sid):
    """What T3 last found out about a provider instance: sign-in, models."""
    d = sb.read_json(os.path.join(base(), "caches", f"{os.path.basename(sid)}.json"), {})
    return d if isinstance(d, dict) else {}


def payload(row, key="payload_json"):
    try:
        d = json.loads(row[key] or "{}") if row else {}
    except ValueError:
        d = {}
    return d if isinstance(d, dict) else {}


def model_args(thread, project):
    """`t3 thread start`'s model arguments. [] = T3's own default. Never something paid per message: refused."""
    bills = billings()

    def free(sel):
        return isinstance(sel, dict) and bills.get(sel.get("instanceId")) in FREE
    if thread:
        used = payload(thread).get("modelSelection")
        if free(used):
            return []
        raise ChatError(paid(bills, used) + " Send /new to start an agent session with another one.")
    conf = sb.read_json(os.path.join(base(), "userdata", "settings.json"), {}) or {}
    own = (conf.get("projectSettingsOverrides") or {}).get(project) or {}
    row = rows("SELECT default_model_selection_json m FROM projection_projects WHERE project_id = ?", project)
    mine = [s for s in (own.get("defaultModelSelection"), payload(row[0] if row else None, "m"),
                        conf.get("defaultModelSelection")) if s]
    spare = [s for s in (own.get("fallbackModelSelection"), conf.get("fallbackModelSelection")) if s]
    if mine and all(free(s) for s in mine + spare):
        return []
    used = [payload(r).get("modelSelection") for r in
            rows(f"SELECT payload_json FROM {P}threads WHERE deleted_at IS NULL ORDER BY updated_at DESC LIMIT 20")]
    first = []  # nothing chosen yet: the default model of a subscription that's signed in
    for sid in bills:
        st = status_of(sid)
        if st.get("status") == "ready" and (st.get("auth") or {}).get("status") == "authenticated":
            first += [{"instanceId": sid, "model": m.get("slug")} for m in st.get("models") or [] if m.get("isDefault")]
    for s in mine + used + first:
        if free(s) and s.get("model"):
            opts = [f"{o['id']}={str(o['value']).lower() if isinstance(o['value'], bool) else o['value']}"
                    for o in s.get("options") or []]
            return ["--provider", s["instanceId"], "--model", s["model"]] + [x for o in opts for x in ("--option", o)]
    raise ChatError(paid(bills, mine[0] if mine else None))


def paid(bills, sel):
    if "api_key" in (bills.get((sel or {}).get("instanceId")), *([] if sel else bills.values())):
        return ("This would run on an API key that's paid per use, on top of any subscription, so I didn't send it. "
                "Sign in with a subscription on your treehouse page.")
    return ("I couldn't find a Claude, ChatGPT or Google subscription this would run on, so I didn't send it. "
            "Sign in on your treehouse page.")


# ---------- conversations ----------

def thread_row(tid):
    got = rows(f"SELECT t.thread_id, t.title, t.project_id, t.payload_json, p.title project, p.workspace_root root "
               f"FROM {P}threads t JOIN projection_projects p USING (project_id) WHERE t.thread_id = ? "
               "AND t.deleted_at IS NULL AND t.archived_at IS NULL AND p.deleted_at IS NULL", str(tid or ""))
    return got[0] if got else None


def project_name(title, root):
    return "" if str(root).rstrip("/").endswith("/scratch") else str(title)


def no_project():
    """T3's "No project": each conversation gets a folder of its own there. T3 makes it on its first use in the app."""
    root = os.path.join(base(), "scratch")
    got = rows("SELECT project_id FROM projection_projects WHERE workspace_root = ? AND deleted_at IS NULL", root)
    if got:
        return got[0]["project_id"]
    os.makedirs(root, exist_ok=True)
    subprocess.run(["t3", "project", "add", root, "--title", "No project", "--base-dir", base()], env=user_env(),
                   stdin=subprocess.DEVNULL, capture_output=True, timeout=60, cwd=HOME)
    return root


def chat_send(req):
    text = str(req.get("text") or "").strip()
    if not text:
        raise ChatError("That message is empty.")
    wake(req)
    row = thread_row(req.get("thread"))  # archived or deleted since: a new one in the same project
    if row:
        model_args(row, None)
        got = t3("send", row["thread_id"], "-", text=text)
        tid = row["thread_id"]
    else:
        project = req.get("project") or no_project()
        got = t3("start", project, "-", *model_args(None, project), text=text)
        tid = got["threadId"]
    return dict(place(tid, got.get("runId")), queued=got.get("delivery") == "queued")


def place(tid, run=None):
    """Where a conversation is now: the turn to wait for (run, or the one that's running) and the one before it."""
    row = thread_row(tid)
    turn = rows(f"SELECT run_id, ordinal FROM {P}runs WHERE thread_id = ? AND (run_id = ? OR ? IS NULL AND status "
                f"NOT IN {ENDED}) ORDER BY ordinal LIMIT 1", tid, run, run)
    return {"thread": tid, "title": row["title"] if row else "", "project": row["project_id"] if row else "",
            "project_name": project_name(row["project"], row["root"]) if row else "",
            "run": turn[0]["run_id"] if turn else None, "after": turn[0]["ordinal"] - 1 if turn else 0}


def chat_open(req):
    row = thread_row(req.get("thread"))
    if not row:
        raise ChatError("That agent session is gone from your T3. Send /threads for the current ones.")
    last = rows(f"SELECT payload_json FROM {P}messages WHERE thread_id = ? AND role = 'assistant' AND streaming = 0 "
                "ORDER BY created_at DESC LIMIT 1", row["thread_id"])
    return dict(place(row["thread_id"]), last=str(payload(last[0]).get("text") or "") if last else "")


def chat_threads(req):
    got = rows(f"SELECT t.thread_id id, t.title, p.title project, p.workspace_root root FROM {P}threads t "
               "JOIN projection_projects p USING (project_id) WHERE t.deleted_at IS NULL AND t.archived_at IS NULL "
               "AND p.deleted_at IS NULL AND json_extract(t.payload_json, '$.lineage.parentThreadId') IS NULL "
               "ORDER BY t.updated_at DESC LIMIT 10")
    return {"threads": [{"id": r["id"], "title": r["title"], "project": project_name(r["project"], r["root"])}
                        for r in got]}


def chat_projects(req):
    got = rows("SELECT p.project_id id, p.title, p.workspace_root root FROM projection_projects p "
               "WHERE p.deleted_at IS NULL AND p.archived_at IS NULL ORDER BY COALESCE((SELECT MAX(updated_at) "
               f"FROM {P}threads t WHERE t.project_id = p.project_id), p.updated_at) DESC LIMIT 30")
    return {"projects": [{"id": r["id"], "title": r["title"]} for r in got if project_name(r["title"], r["root"])]}


# ---------- waiting for the answer ----------

def chat_wait(req):
    """What happens next in a conversation after turn `after`, whichever comes first:
      {after, run, status, reply, error}   a turn ended: one sent from the chat (mine), or one the agent's own
                                           background work woke. Turns the person typed in T3 are passed over
      {asked, questions}                   the agent waits for an answer (questions [] = T3 has to be opened for it)
      {idle}                               nothing runs or will wake up by itself
      {}                                   nothing yet, ask again"""
    tid, after, mine = str(req["thread"]), int(req.get("after") or 0), set(req.get("mine") or ())
    start, quiet, woken = time.time(), None, False
    while True:
        turn = next(iter(rows(f"SELECT run_id, ordinal, status FROM {P}runs WHERE thread_id = ? AND ordinal > ? "
                              "ORDER BY ordinal LIMIT 1", tid, after)), None)
        if turn and turn["status"] in ENDED:
            quiet, after = None, turn["ordinal"]
            more = rows(f"SELECT run_id FROM {P}runs WHERE thread_id = ? AND "
                        "json_extract(payload_json, '$.restartContinuationOfRunId') = ?", tid, turn["run_id"])
            if more:  # T3 restarted in the middle and goes on in a new turn
                mine.add(more[0]["run_id"])
            elif turn["run_id"] in mine or not typed_in_t3(turn["run_id"]):
                wake(req)
                got = dict(answer(tid, turn), after=after)
                if got["reply"] or turn["run_id"] in mine:
                    return got
            continue
        if turn:
            quiet = None
            ask = question(tid)
            if ask and ask["asked"] != req.get("asked"):
                return dict(ask, after=after, **title_of(tid))
            if not woken:  # a turn waits in a T3 that was stopped: it goes on when T3 is back
                wake(req)
                woken = True
        elif not works_on(tid):
            quiet = quiet or time.time()
            if time.time() - quiet >= GRACE_S:
                return {"idle": True, "after": after}
        waited = time.time() - start
        if waited > WAIT_S:
            return {"after": after}
        time.sleep(1 if waited < 60 else 3)


def title_of(tid):
    got = place(tid)
    return {k: got[k] for k in ("title", "project", "project_name")}


def typed_in_t3(run):
    got = rows(f"SELECT payload_json FROM {P}messages WHERE run_id = ? AND role = 'user' ORDER BY created_at LIMIT 1", run)
    return bool(got) and payload(got[0]).get("createdBy") == "user"


def works_on(tid):
    """Will the agent wake up by itself: a command it left running, or agents it started?"""
    since = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(time.time() - BACKGROUND_S))
    return bool(rows(f"SELECT 1 FROM {P}provider_threads WHERE thread_id = ? AND updated_at > ? AND "
                     "json_array_length(payload_json, '$.pendingBackgroundTasks') > 0 LIMIT 1", tid, since)
                or rows(f"SELECT 1 FROM {P}runs r JOIN {P}threads t USING (thread_id) WHERE r.requested_at > ? AND "
                        f"json_extract(t.payload_json, '$.lineage.parentThreadId') = ? AND r.status NOT IN {ENDED} "
                        "LIMIT 1", since, tid))


def answer(tid, turn):
    got = t3("show", tid, "--messages", "50")
    said = [m.get("text") or "" for m in got.get("messages") or []
            if m.get("role") == "assistant" and m.get("runId") == turn["run_id"]]
    return dict(title_of(tid), run=turn["run_id"], status=turn["status"], reply=said[-1] if said else "",
                error=sb.printable(str(got.get("error") or ""))[:300] if turn["status"] == "failed" else "")


def question(tid):
    got = rows(f"SELECT runtime_request_id id, kind FROM {P}runtime_requests WHERE thread_id = ? AND status = 'pending' "
               "ORDER BY created_at LIMIT 1", tid)
    if not got:
        return None
    item = rows(f"SELECT payload_json FROM {P}turn_items WHERE thread_id = ? AND type = 'user_input_request' AND "
                "json_extract(payload_json, '$.requestId') = ?", tid, got[0]["id"])
    return {"asked": got[0]["id"], "questions": [
        {"question": str(q.get("question") or ""), "options": [
            {"label": str(o.get("label") or ""), "about": str(o.get("description") or "")}
            for o in q.get("options") or [] if isinstance(o, dict)]}
        for q in payload(item[0] if item else None).get("questions") or [] if isinstance(q, dict)]}
