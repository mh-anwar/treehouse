"""`box serve`, `box running`, `box janitor`, `box clean`, `box restore`: what runs and what gets cleaned up."""

import argparse
import contextlib
import json
import os
import re
import shlex
import shutil
import socket
import stat
import subprocess
import sys
import time

import sbcommon as sb
import sbrunning
from sbboxcore import (
    BRAND, CFG, HOME, ME, T3_PROXY, T3_UNIT, UNIT_DIR, archive_until_text, emit, fmt_ts, my_limits, ports, sctl,
    sd_escape, size_text, stdin_json, unit)
from sbboxask import admin_request


def port_in_use(p):
    for fam, addr in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
        s = socket.socket(fam, socket.SOCK_STREAM)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((addr, p))
        except OSError:
            return True
        finally:
            s.close()
    return False


def cmd_ports(a):
    r = ports()
    if not r:
        sys.exit(f"you are not a {BRAND} friend account; any free port is fine")
    used = [p for p in range(r[0], r[1] + 1) if port_in_use(p)]
    print(f"your ports: {r[0]}-{r[1]}  ({r[0]} and {r[1]} are reserved for your T3 server)")
    print("in use: " + (", ".join(map(str, used)) or "none"))


# ---------- heavy: same as the `heavy` command (bin/sharedbox-heavy) ----------

def cmd_heavy(a):
    cmd = a.cmd[1:] if a.cmd and a.cmd[0] == "--" else a.cmd
    if not cmd:
        sys.exit("usage: box heavy -- COMMAND...")
    wrapper = os.path.join(os.path.dirname(os.path.realpath(__file__)), "sharedbox-heavy")
    try:
        if os.access(wrapper, os.X_OK):
            os.execv(wrapper, [wrapper, "--"] + cmd)
        os.execvp(cmd[0], cmd)
    except FileNotFoundError:
        sys.exit(f"box heavy: command not found: {cmd[0]}")


# ---------- boost ----------

def cmd_boost(a):
    """Gone: memory limits are dynamic now. Kept so old habits get an answer instead of an error."""
    lim = my_limits()
    msg = (f"Not needed any more: this account may already use up to {size_text(lim['MEMORY_MAX'])} of RAM while "
           f"nobody else needs it ({size_text(lim.get('MEMORY_LOW')) or 'an equal share'} is guaranteed). "
           "`box help memory` explains.")
    if a.json:
        print(json.dumps({"ok": True, "message": msg, "until": 0}))
        return
    print(msg)


# ---------- running ----------

def cmd_running(a):
    if a.op == "keep":  # Home's "Still need it?" -> Keep it: don't flag it for a week
        if not a.key:
            sys.exit("box running keep KEY (the key from `box running`)")
        return emit(portal_running_ok(a.key), a.json)
    if a.op == "stop":  # the Running card's Stop: only when the user asked for it
        if not a.key:
            sys.exit("box running stop KEY (the key from `box running`)")
        return emit(portal_running_stop(a.key, force=a.force), a.json)
    items = sbrunning.with_meta(sbrunning.running(ME.pw_uid, HOME), HOME)
    if a.json:
        print(json.dumps([{k: v for k, v in it.items() if k not in ("ids",)} for it in items], indent=2))
        return
    if not items:
        print("nothing running for this account")
        return
    lim = my_limits()
    total = sum(it["mem"] for it in items)
    print(f"{sb.size_text(total)} in use; {size_text(lim.get('MEMORY_LOW')) or '?'} guaranteed, "
          f"up to {size_text(lim['MEMORY_MAX'])} while the machine has it free\n")
    print(f"{'RAM':>7}  {'KIND':<10} {'UP':>7} {'CPU':>6}  NAME")
    for it in items:
        print(f"{sb.size_text(it['mem']):>7}  {sbrunning.KIND_LABEL.get(it['kind'], it['kind']):<10} "
              f"{sbrunning.ago(it.get('age')):>7} {sbrunning.cpu_avg(it):>5}%  {sb.printable(it['name'])}"
              + (f"  ({sb.printable(it['about'])[:90]})" if it.get("about") else
                 f"  (no description yet, started with {sb.printable(it['exec'])[:60]}: box serve describe "
                 f"{it['name']} --about ...)" if it.get("exec") else
                 f"  ({sb.printable(it['detail'])[:70]})" if it.get("detail") else "")
              + ("  [keep running]" if it.get("keep") else "")
              + (f"  [stop key {it['key']}]" if it.get("key") and it.get("stop") and it["stop"] != "t3" else ""))
    print("\nCPU = average since it started. Your user can stop containers, servers and terminals on their page, or "
          "ask you to: `box running stop KEY`. Agents never stop them on their own.")


# ---------- janitor: what finished agent sessions left running (lib/sbsweep.py; root looks every 2 minutes) ----------

JANITOR_SUMMARY = os.path.join(sb.STATE_DIR, "janitor", "summary.json")
KEEP_FILE = os.path.join(HOME, ".config", "treehouse", "keep-running")


def service_advice():
    """Read only this account's recent, root-published observations. Never inspect services here."""
    path = os.path.join(sb.USER_STATE, ME.pw_name, "service-idle.json")
    limit = 64 << 10
    try:
        with open(path, "rb", opener=lambda p, flags: os.open(p, flags | os.O_NOFOLLOW | os.O_NONBLOCK)) as f:
            st = os.fstat(f.fileno())
            if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or st.st_gid != ME.pw_gid
                    or stat.S_IMODE(st.st_mode) != 0o640 or st.st_size > limit):
                return None
            report = json.loads(f.read(limit + 1))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(report, dict) or report.get("version") != 1:
        return None
    ts, items = report.get("generatedAt"), report.get("items")
    if (type(ts) is not int or not 0 <= time.time() - ts <= 600
            or not isinstance(items, list) or not 0 < len(items) <= 60):
        return None
    seen = set()
    for item in items:
        if not isinstance(item, dict) or set(item) - {"usage"} != {"kind", "name", "reason", "evidence", "recovery"}:
            return None
        if "usage" in item:
            usage = item["usage"]
            if (not isinstance(usage, dict) or set(usage) != {"uptimeSeconds", "rssMiB"}
                    or any(type(n) is not int or not 0 <= n <= 2**53 - 1 for n in usage.values())):
                return None
        kind, name, reason = item["kind"], item["name"], item["reason"]
        if (kind not in ("database", "server") or not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", name)
                or not isinstance(item["evidence"], str)
                or not re.fullmatch(r"No connections in [1-9][0-9]* checks over [1-9][0-9]* minutes[.]", item["evidence"])):
            return None
        # Only display fixed hints for the observed service. No free-form shell commands.
        recovery = item["recovery"]
        managed = kind == "server" and recovery == f"box serve start {name}"
        if ((recovery != f"docker start {name}" and not managed) or recovery in seen
                or (reason != f"Review this idle {kind}."
                    and not (managed and reason == "This server is marked safe to stop."))):
            return None
        seen.add(recovery)
    return {"generatedAt": ts, "items": items}


def janitor_report():
    """This account's findings from root's last look (USER_STATE/<me>/janitor.json, readable only by us)."""
    try:
        rep = sb.read_json(os.path.join(sb.USER_STATE, ME.pw_name, "janitor.json"), {}) or {}
    except OSError:
        return None
    return rep if isinstance(rep, dict) else {}


def janitor_view(with_summary=False):
    rep = janitor_report()
    readable = rep is not None
    rep = rep or {}
    out = {"ok": readable, "mode": str(rep.get("mode") or str(CFG.get("JANITOR_MODE") or "report")),
           "hackathon": bool(rep.get("hackathon")), "ts": int(rep.get("ts") or 0),
           "items": [i for i in rep.get("items") or [] if isinstance(i, dict)],
           "done": [d for d in rep.get("done") or [] if isinstance(d, dict)]}
    if not readable:
        out["error"] = "Your cleanup report is unavailable. Try again after the next sweep."
    if with_summary:
        try:
            s = sb.read_json(JANITOR_SUMMARY, {}) or {}
        except OSError:
            s = {}
        out["machine"] = s if isinstance(s, dict) else {}
    return out


def janitor_mode_line(v):
    if v["mode"] == "off":
        return "Cleanup is off on this machine: nothing is looked at or stopped."
    if v["mode"] == "act" and v["hackathon"]:
        return "Cleanup only reports during hackathon mode: nothing is stopped by itself until it ends."
    if v["mode"] == "act":
        return ("Cleanup stops what finished agent sessions left behind by itself, after its waiting time. "
                "Everything else is only shown.")
    return "Cleanup only reports for now: nothing is stopped by itself. The owner can turn stopping on."


def janitor_find(ident):
    v = janitor_view()
    return next((i for i in v["items"] if i.get("id") == ident), None) if re.fullmatch(r"[0-9a-f]{8}", ident or "") \
        else None


def janitor_keep(ident):
    """Never touch this one again: its scope or container name goes on ~/.config/treehouse/keep-running (the list
    the database idle stop reads too)."""
    it = janitor_find(ident)
    if not it:
        return {"ok": False, "error": "No finding with that id any more (box janitor lists the current ones)."}
    name = it.get("unit") if it.get("rule") in ("leftover", "leftover-server", "orphan-session") else \
        it.get("name") if it.get("rule") == "job-container" else None
    if not name or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.@:-]{0,160}", name):
        return {"ok": False, "error": "That one is only ever shown, never stopped by itself, so there is nothing to "
                                      "keep."}
    os.makedirs(os.path.dirname(KEEP_FILE), exist_ok=True)
    try:
        with open(KEEP_FILE) as f:
            have = {ln.strip() for ln in f}
    except OSError:
        have = set()
    if name not in have:
        with open(KEEP_FILE, "a") as f:
            f.write(name + "\n")
    return {"ok": True, "message": "Kept: the cleanup won't stop it.", "kept": name, "keep_file": KEEP_FILE}


def _same_proc(pid, start):
    try:
        with open(f"/proc/{int(pid)}/stat") as f:
            st = f.read()
        return int(st[st.rindex(")") + 2:].split()[19]) == int(start)
    except (OSError, ValueError, IndexError, TypeError):
        return False


def janitor_stop(ident):
    """Stop one finding now, as this account (only when the person asked: agents never stop things on their own)."""
    import sbagents
    it = janitor_find(ident)
    if not it:
        return {"ok": False, "error": "No finding with that id any more (box janitor lists the current ones)."}
    rule = it.get("rule")
    if rule in ("leftover", "leftover-server", "orphan-session"):
        unit = it.get("unit") or ""
        if not sbagents.t3_scope_provider(unit):
            return {"ok": False, "error": "That isn't something the cleanup can stop."}
        r = sctl("stop", "--", unit, capture=True)
        if r.returncode != 0:
            return {"ok": False, "error": "Couldn't stop it: " + (r.stderr or r.stdout or "").strip()[-300:]}
        return {"ok": True, "message": "Stopped what that finished session left running."}
    if rule == "job-container":
        cid = it.get("cid") or ""
        if not re.fullmatch(r"[0-9a-f]{64}", cid) or not shutil.which("docker"):
            return {"ok": False, "error": "Docker isn't reachable for this account right now."}
        env = dict(os.environ, DOCKER_HOST=os.environ.get("DOCKER_HOST") or f"unix:///run/user/{ME.pw_uid}/docker.sock")
        r = subprocess.run(["docker", "stop", "--time", "30", cid], env=env, capture_output=True, text=True,
                           timeout=120)
        if r.returncode != 0:
            return {"ok": False, "error": "Couldn't stop it: " + (r.stderr or r.stdout or "").strip()[-300:]}
        return {"ok": True, "message": "Stopped the container."}
    if rule in ("stuck-check", "zombies"):
        pid, start = it.get("pid"), it.get("start")
        if not _same_proc(pid, start):
            return {"ok": False, "error": "It already ended."}
        import signal
        try:
            os.kill(int(pid), signal.SIGTERM if rule == "stuck-check" else signal.SIGCHLD)
        except OSError as e:
            return {"ok": False, "error": f"Couldn't signal it: {e.strerror or e}"}
        return {"ok": True, "message": "Stopped it." if rule == "stuck-check" else "Reminded its parent to collect "
                                                                                    "them."}
    return {"ok": False, "error": "That one can't be stopped from here; restart the program that holds it."}


def janitor_text(v):
    if not v["ok"]:
        return v["error"]
    lines = [janitor_mode_line(v)]
    if v["ts"] and time.time() - v["ts"] > 900:
        lines.append(f"(Last look {sbrunning.ago(time.time() - v['ts'])} ago.)")
    elif not v["ts"]:
        lines.append("(It hasn't looked yet: give it a few minutes.)")
    auto = [i for i in v["items"] if i.get("verdict") == "auto"]
    flag = [i for i in v["items"] if i.get("verdict") == "flag"]
    acting = v["mode"] == "act" and not v["hackathon"]

    def row(i):
        bits = [sb.printable(i.get("what", ""))[:120]]
        if i.get("mem"):
            bits.append(sb.size_text(i["mem"]))
        if i.get("ports"):
            bits.append("port " + ", ".join(str(p) for p in i["ports"][:3]))
        return f"  [{i.get('id')}] " + " · ".join(bits) + f"\n      {sb.printable(i.get('why', ''))[:240]}"
    if auto:
        lines.append("\n" + ("Will stop unless used:" if acting else "Would stop, if stopping were on:"))
        for i in auto:
            when = "now" if not i.get("in") else f"in {sbrunning.ago(i['in'])}"
            lines.append(row(i) + f"\n      {'Stops' if acting else 'Would stop'} {when}. Keep it: box janitor keep "
                                  f"{i.get('id')}")
    if flag:
        lines.append("\nWorth a look (never stopped by itself):")
        for i in flag:
            lines.append(row(i) + (f"\n      {sb.printable(i['fix']).replace('ID', i.get('id', ''))[:160]}"
                                   if i.get("fix") else ""))
    if not auto and not flag:
        lines.append("\nNothing left behind: every process belongs to something still running.")
    done = [d for d in v["done"] if d.get("done") and time.time() - float(d.get("ts") or 0) < 86400]
    if done:
        lines.append(f"\nStopped in the last day: {len(done)} (" + ", ".join(
            sb.printable(d.get("what", ""))[:60] for d in done[-3:]) + ")")
    if advice := v.get("serviceAdvice"):
        lines.append(f"\nIdle services in your account at {fmt_ts(advice['generatedAt'])}. Review only.")
        for item in advice["items"]:
            lines.append(f"  {item['name']} · {item['reason']} {item['evidence']}")
            if usage := item.get("usage"):
                minutes = usage["uptimeSeconds"] // 60
                age = f"{minutes // 1440}d {minutes // 60 % 24}h" if minutes >= 1440 else f"{minutes // 60}h {minutes % 60}m"
                lines.append(f"      Up at least {age} · {usage['rssMiB']} MiB summed resident memory.")
            lines.append(f"      If stopped, restart with {item['recovery']}")
    lines.append("\nbox janitor stop ID stops one now (only when your user asks). box help janitor explains the rules.")
    return "\n".join(lines)


def janitor_machine_text(m):
    if not m:
        return "No machine-wide report yet."
    rows = m.get("accounts") or {}
    out = [f"Whole machine (last look {sbrunning.ago(time.time() - float(m.get('ts') or 0))} ago): "
           f"{m.get('done_24h', 0)} stopped in the last day, {sb.size_text(int(m.get('freed_24h') or 0))} freed."]
    if not rows:
        out.append("  Nothing left behind in any account.")
    for name, r in sorted(rows.items()):
        if isinstance(r, dict):
            out.append(f"  {sb.printable(name)[:32]}: {r.get('auto', 0)} would stop ({r.get('ready', 0)} ready), "
                       f"{r.get('flag', 0)} worth a look, {sb.size_text(int(r.get('mem') or 0))}")
    return "\n".join(out)


def cmd_janitor(a):
    if a.op == "keep":
        res = janitor_keep(a.arg or "")
        return emit(res, a.json, text=f"{res.get('message')} ({res.get('kept')} is on your keep list, {KEEP_FILE}.)"
                    if res.get("ok") else None)
    if a.op == "stop":
        return emit(janitor_stop(a.arg or ""), a.json)
    if a.op == "act":
        if ME.pw_name not in sb.admin_users(CFG):
            sys.exit("Only the owner turns stopping on or off.")
        if a.arg not in ("on", "off"):
            sys.exit("box janitor act on|off")
        return emit(admin_request({"action": "janitor", "op": "act" if a.arg == "on" else "report"}, 60), a.json)
    owner = ME.pw_name in sb.admin_users(CFG)
    v = janitor_view(with_summary=owner and a.all)
    if advice := service_advice():
        v["serviceAdvice"] = advice
    if a.json:
        print(json.dumps(v, indent=2))
        return
    print(janitor_text(v))
    if owner and a.all:
        print("\n" + janitor_machine_text(v.get("machine")))


# ---------- serve ----------

def list_services():
    r = sctl("list-units", "--all", "--plain", "--no-legend", "--type=service", "sb-*", capture=True)
    out = []
    for line in r.stdout.splitlines():
        parts = line.split(None, 4)
        if len(parts) >= 4 and parts[0].startswith("sb-") and parts[0] not in (T3_UNIT, T3_PROXY):  # T3, not theirs
            out.append({"name": parts[0][3:-8], "state": parts[3] if parts[2] == "active" else parts[2]})
    seen = {s["name"] for s in out}
    try:  # stopped with `box serve stop` (disabled): systemd unloads it, but its unit file is still ours
        files = sorted(os.listdir(UNIT_DIR))
    except OSError:
        files = []
    for fn in files:
        n = fn[3:-8] if fn.startswith("sb-") and fn.endswith(".service") else ""
        if n and n not in seen and fn not in (T3_UNIT, T3_PROXY):
            out.append({"name": n, "state": "stopped"})
    return out


SERVE_USAGE = ('box serve add NAME --about "what it does, in one plain sentence" (--important | --safe-to-stop) '
               '[--keep-running] [--hackathon-pause] [--project P] [--port P] [--url URL] -- COMMAND...')


def serve_opts(argv, need_cmd=False):
    """`box serve` options can come anywhere after NAME (argparse's REMAINDER would swallow them as the command):
    everything before the first "--" is options, everything after it the command."""
    if "--" in argv:
        i = argv.index("--")
        opts, cmd = argv[:i], argv[i + 1:]
    elif need_cmd:
        k = 0  # no "--": options first, the command from its first word that isn't an option or an option's value
        vals = ("--about", "--project", "--port", "--url")
        while k < len(argv) and argv[k].startswith("--"):
            k += 2 if argv[k] in vals else 1
        opts, cmd = argv[:k], argv[k:]
    else:
        opts, cmd = argv, []
    ap = argparse.ArgumentParser(prog="box serve", add_help=False)
    ap.add_argument("--about"); ap.add_argument("--project"); ap.add_argument("--url")
    ap.add_argument("--port", type=int)
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--important", action="store_true"); g.add_argument("--safe-to-stop", action="store_true")
    k = ap.add_mutually_exclusive_group()
    k.add_argument("--keep-running", action="store_true"); k.add_argument("--no-keep-running", action="store_true")
    h = ap.add_mutually_exclusive_group()
    h.add_argument("--hackathon-pause", action="store_true"); h.add_argument("--no-hackathon-pause", action="store_true")
    ap.add_argument("--follows-main", action="store_true")
    o, extra = ap.parse_known_args(opts)
    if extra:
        sys.exit(f"box serve: unknown option {extra[0]}. Usage: {SERVE_USAGE}")
    return o, cmd


def serve_creator():
    """Who made it: this account, plus the agent and T3 thread when the environment says (no secrets)."""
    agent = os.environ.get("AI_AGENT", "")
    agent = ("Claude Code" if agent.startswith("claude") or os.environ.get("CLAUDECODE") else
             "Codex" if agent.startswith("codex") or os.environ.get("CODEX_SANDBOX") or os.environ.get("CODEX_HOME")
             else "opencode" if agent.startswith("opencode") else
             "Antigravity" if agent.startswith(("antigravity", "gemini")) else agent.split("_")[0][:40])
    thread = os.environ.get("T3CODE_THREAD_ID", "")
    return {"by": ME.pw_name, "agent": agent, "thread": thread if re.fullmatch(r"[A-Za-z0-9:_.-]{1,80}", thread) else ""}


def default_project(wd):
    """The project a server belongs to: the first folder under ~ it runs from, else ""."""
    if wd.startswith(HOME + "/"):
        return wd[len(HOME) + 1:].split("/")[0][:80]
    return ""


def meta_lines(meta):
    """The X-Treehouse-* lines for a unit's [Unit] section (see sbrunning.META_KEYS)."""
    out = []
    for k, key in sbrunning.META_KEYS.items():
        v = meta.get(key)
        if key == "keep":
            v = "yes" if v else ""
        if v:
            out.append(f"X-Treehouse-{k}={sd_escape(sbrunning.meta_value(v, 300))}")
    return out


def keep_lines(keep):
    """[Service] lines that depend on keep-running: always restart it (even after an out-of-memory stop), and ask
    systemd-oomd to pick something else when memory runs out (it honours that for the account's own services)."""
    return ["Restart=always", "RestartSec=5", "ManagedOOMPreference=omit"] if keep else ["Restart=on-failure", "RestartSec=5"]


PORT_ARGS = ("$PORT", "${PORT}")


def serve_unit_text(name, wd, port, cmd, meta):
    follows = bool(meta.get("follows_main"))
    body = ["[Unit]", f"Description={sd_escape(sbrunning.meta_value(meta.get('about') or 'box serve ' + name, 200))}",
            *(["# treehouse:follows-main=1"] if follows else []),
            *meta_lines(meta), "StartLimitIntervalSec=600", "StartLimitBurst=10", "",
            "[Service]", f"WorkingDirectory={sd_escape(wd)}",
            f"Environment=PATH={sd_escape(os.environ.get('PATH', '/usr/bin:/bin'))}"]
    if port is not None:
        body.append(f"Environment=PORT={port}")
    if follows:
        body.append(f"ExecCondition=/usr/local/sbin/sharedbox-successor may-run {name}")
    # an argument that is exactly $PORT or ${PORT} is left for systemd to fill in (from Environment=PORT); anything
    # else is passed as written ($ doubled), so `--port=$PORT` needs `sh -c` (box help servers)
    exec_line = " ".join("${PORT}" if port is not None and x in PORT_ARGS else sd_escape(shlex.quote(x)) for x in cmd)
    body += [f"ExecStart={exec_line}", *keep_lines(meta.get("keep")),
             "", "[Install]", *([] if follows else ["WantedBy=default.target"]), ""]
    return "\n".join(body)


class ServerBusy(SystemExit):
    """Another change to this server hasn't ended. A command ends with this text."""


SERVER_WAIT = 15      # seconds. A server that calls `box serve` on itself while it is being restarted must not wait for good


@contextlib.contextmanager
def server_lock(u):
    """One change to a server at a time: its unit file, its start and the note of what it was started with belong together."""
    os.makedirs(os.path.dirname(applied_path(u)), mode=0o700, exist_ok=True)
    held = False
    try:
        with sb.file_lock(applied_path(u) + ".lock", wait=SERVER_WAIT):
            held = True
            yield
    except TimeoutError:
        if held:
            raise
        raise ServerBusy(f"Another change to {u[3:-8]} is still under way, so nothing was changed. Try again in a moment.") from None


def _rewrite_meta(name, meta):
    """Change a server's description / settings in place: its unit file keeps everything else. server_lock is held."""
    path = os.path.join(UNIT_DIR, f"sb-{name}.service")
    with open(path) as f:
        lines = f.read().splitlines()
    drop = ("X-Treehouse-", "Restart=", "RestartSec=", "ManagedOOMPreference=")
    out = []
    for ln in lines:
        if ln.startswith(drop):
            continue
        if ln.startswith("Description="):
            ln = f"Description={sd_escape(sbrunning.meta_value(meta.get('about') or 'box serve ' + name, 200))}"
            out.append(ln)
            out += meta_lines(meta)
            continue
        out.append(ln)
        if ln.startswith("ExecStart="):
            out += keep_lines(meta.get("keep"))
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)
    sctl("daemon-reload")


def serve_meta(name):
    return sbrunning.server_meta(HOME, name)


def server_line(s, meta, ip=""):
    """One server for `box serve ls`: name, state, what it's for, settings."""
    bits = [f"{s['name']:<20} {s['state']:<10}" + (f" port {meta['port']}" if meta.get("port") else "")]
    bits.append("    " + (meta.get("about") or "No description yet. Started with: " + (meta.get("exec") or "?")[:120]
                          + f"\n    Add one: box serve describe {s['name']} --about \"what it does\" --important|--safe-to-stop"))
    flags = [x for x in ("keep running" if meta.get("keep") else "",
                         "may pause during hackathons" if meta.get("hackathon") == "pause" else "",
                         {"important": "important", "safe-to-stop": "safe to stop"}.get(meta.get("importance"), ""),
                         f"project {meta['project']}" if meta.get("project") else "",
                         f"made by {meta.get('by')}" + (f" ({meta['agent']})" if meta.get("agent") else "")
                         if meta.get("by") else "") if x]
    if flags:
        bits.append("    " + " · ".join(flags))
    url = meta.get("url") or (f"http://{ip}:{meta['port']}/" if ip and meta.get("port") else "")
    if url:
        bits.append("    " + url)
    return "\n".join(bits)



def temporary_dir(d):
    """A folder that gets deleted on its own: a T3 worktree (removed with its thread), /tmp and the like. A service
    started there fails forever once it's gone (systemd: 200/CHDIR), silently."""
    d = os.path.realpath(d)
    under = lambda r: d == r or d.startswith(r + "/")  # noqa: E731
    if under(os.path.realpath(os.path.join(HOME, ".t3", "worktrees"))):
        return True
    if under(os.path.realpath(HOME)):
        return False
    return any(under(r) for r in ("/tmp", "/var/tmp", "/dev/shm", "/run/user"))


def serve_workdir(cwd, cmd):
    """(WorkingDirectory, note) for `box serve add`; (None, error) when the service would break later.
    From a temporary folder: the command's own folder if that lasts, else ~. Refused when the command or a file it
    names lives in the temporary folder: it would stop working as soon as the folder is deleted."""
    if not temporary_dir(cwd):
        return cwd, ""
    fix = ("Run `box serve add` from the project's own folder in ~ (or put the code in ~/services/NAME) "
           "and use full paths.")
    if temporary_dir(cmd[0]):
        return None, (f"box serve: {cmd[0]} is in a temporary folder (a T3 worktree or /tmp); the service would stop "
                      f"for good once that folder is deleted. {fix}")
    for arg in cmd[1:]:
        if arg.startswith("-") or os.path.isabs(arg) or "/" not in arg and "." not in arg:
            continue
        if os.path.exists(os.path.join(cwd, arg)):
            return None, (f"box serve: {arg} is in {cwd}, a temporary folder (a T3 worktree or /tmp); the service "
                          f"would stop for good once that folder is deleted. {fix}")
    exe_dir = os.path.dirname(cmd[0])
    wd = exe_dir if exe_dir.startswith(HOME + "/") and not temporary_dir(exe_dir) else HOME
    return wd, (f"note: {cwd} is a temporary folder, so the service runs in {wd} instead "
                "(it would stop for good once the folder is deleted).")


def broken_services():
    """This account's `box serve` units whose folder is gone (they fail with 200/CHDIR at every start)."""
    out = []
    try:
        files = sorted(os.listdir(UNIT_DIR))
    except OSError:
        return out
    for fn in files:
        if not (fn.startswith("sb-") and fn.endswith(".service")) or fn in ("sb-t3.service", T3_PROXY):
            continue
        try:
            with open(os.path.join(UNIT_DIR, fn)) as f:
                wd = next((ln.split("=", 1)[1].strip() for ln in f if ln.startswith("WorkingDirectory=")), "")
        except OSError:
            continue
        wd = wd.replace("%%", "%").replace("$$", "$")
        if wd and not wd.startswith(("~", "-")) and not os.path.isdir(wd):
            out.append({"name": fn[3:-8], "dir": wd})
    return out


def unit_run_lines(u):
    """The lines of a server's unit file that decide what runs: a running one needs a restart to follow them. None
    without the file. Descriptions and restart rules count at once."""
    try:
        with open(os.path.join(UNIT_DIR, u)) as f:
            return [ln for ln in f.read().splitlines() if ln.startswith(("WorkingDirectory=", "Environment=", "ExecCondition=", "ExecStart="))]
    except OSError:
        return None


def applied_path(u):
    return os.path.join(HOME, ".sharedbox", "serve-applied", u + ".json")


def note_applied(u, lines):
    """Remember what a server was last started with (None: forget it). A lost note costs one restart, never a wrong answer."""
    try:
        if lines is None:
            os.unlink(applied_path(u))
        else:
            os.makedirs(os.path.dirname(applied_path(u)), mode=0o700, exist_ok=True)
            sb.write_json(applied_path(u), lines, mode=0o600)
    except OSError:
        pass


def cmd_serve(a):
    if a.name and a.action not in ("ls", "logs"):
        with server_lock(unit(a.name)):
            return _cmd_serve(a)
    return _cmd_serve(a)


def _cmd_serve(a):
    act = a.action
    if act == "ls":
        svcs = list_services()
        if not svcs:
            print(f"No servers yet. Start one with: {SERVE_USAGE}")
        ip = sb.tailscale_ip4() or ""
        if getattr(a, "json", False) or "--json" in (a.cmd or []):
            print(json.dumps({"ok": True, "servers": [dict(s, **serve_meta(s["name"])) for s in svcs]}))
            return
        for s in svcs:
            print(server_line(s, serve_meta(s["name"]), ip))
        return
    if not a.name:
        sys.exit(f"usage: box serve {act} NAME")
    u = unit(a.name)
    if act == "add":
        o, cmd = serve_opts(a.cmd or [], need_cmd=True)
        if a.port is not None and o.port is None:
            o.port = a.port
        if not cmd:
            sys.exit(f"usage: {SERVE_USAGE}")
        missing = []
        if not (o.about or "").strip():
            missing.append('--about "one plain sentence: what it does and who uses it"')
        if not (o.important or o.safe_to_stop or o.keep_running):
            missing.append("--important (people rely on it) or --safe-to-stop (fine to stop when memory is short)")
        if missing:
            sys.exit("box serve add needs to know what this server is, so people looking at the machine can tell. "
                     "Add " + " and ".join(missing) + f".\nExample: box serve add {a.name} --about \"Telegram bot for "
                     f"the study group\" --important --keep-running -- {shlex.join(cmd)[:80]}\nFull form: {SERVE_USAGE}")
        exe = shutil.which(cmd[0])
        if not exe:
            sys.exit(f"command not found: {cmd[0]}")
        cmd[0] = os.path.abspath(exe)
        wd, why = serve_workdir(os.getcwd(), cmd)
        if wd is None:
            sys.exit(why)
        if why:
            print(why, file=sys.stderr)
        r = ports()
        port, before = o.port, unit_run_lines(u)
        ran = bool(before) and sctl("is-active", u, capture=True).stdout.strip() in ("active", "activating", "reloading")
        old = portal_unit_port(a.name) if before and port is None else ""
        if old.isdigit():      # a changed server keeps its port: links to it go on working
            if ran or not port_in_use(int(old)):
                port = int(old)
            elif not r:
                sys.exit(f"{a.name} had port {old}, and something else uses that now. Pick a free one (`ss -ltn` lists the ones "
                         f"in use) and add it: box serve add {a.name} --port N ...")
        if not r and port is None and any("$PORT" in x or "${PORT}" in x for x in cmd):
            sys.exit("This account has no fixed port range, so there's no $PORT to give: pick a free port (`ss -ltn` "
                     f"lists the ones in use) and add it: box serve add {a.name} --port N ...")
        if r and port is None:
            port = next((p for p in range(r[0] + 1, r[1]) if not port_in_use(p)), None)  # first+last: T3
            if port is None:
                sys.exit(f"Every port this account may use ({r[0] + 1}-{r[1] - 1}) is taken, so nothing was changed. Stop or remove a "
                         "server you don't need: box serve ls")
        if r and port in r:
            sys.exit(f"port {port} is reserved for your T3 server; pick one from {r[0] + 1}-{r[1] - 1}")
        if r and port is not None and not (r[0] <= port <= r[1]):
            print(f"warning: port {port} is outside your range {r[0]}-{r[1]}", file=sys.stderr)
        if wd.startswith(HOME + "/") and wd != HOME:
            print(f"note: the project this runs from won't be archived while this server exists (even if stopped). "
                  f"`box serve rm {a.name}` releases it.", file=sys.stderr)
        meta = dict(serve_creator(), about=o.about.strip(), project=(o.project or default_project(wd)),
                    created=time.strftime("%Y-%m-%d %H:%M"), url=o.url or "", keep=bool(o.keep_running),
                    follows_main=bool(o.follows_main),
                    importance="important" if o.important or o.keep_running else "safe-to-stop",
                    hackathon="pause" if o.hackathon_pause and not o.keep_running else "")
        os.makedirs(UNIT_DIR, exist_ok=True)
        followed = sb.read_json(applied_path(u), None)     # what the running one was started with, when that is known
        note_applied(u, None)       # unknown until the start below has worked, so a retry after a failure restarts it
        with open(os.path.join(UNIT_DIR, u), "w") as f:
            f.write(serve_unit_text(a.name, wd, port, cmd, meta))
        sctl("daemon-reload")
        changed = unit_run_lines(u) != followed
        r2 = _serve_op("restart" if ran and changed else "start", u)     # start leaves a running one as it is
        if r2.returncode == 0 and ran and not changed:
            note_applied(u, followed)
        if r2.returncode and r2.stderr:
            print(r2.stderr.strip()[-300:], file=sys.stderr)
        if r2.returncode == 0 and ran and not changed:
            print(f"{a.name} already runs exactly this" + (f" on port {port}" if port else "") + ", so it wasn't restarted; "
                  f"its description is saved. To start it again: box serve restart {a.name}")
        elif r2.returncode == 0:
            print(("restarted" if ran else "started") + f" {a.name}" + (" with its new settings" if ran else "")
                  + (f" on port {port} (also in $PORT)" if port else "")
                  + (". It's marked keep running: nothing stops it automatically" if meta["keep"] else "")
                  + f". logs: box serve logs {a.name}")
        else:
            print(f"Couldn't start {a.name}. See why: box serve logs {a.name}", file=sys.stderr)
        sys.exit(r2.returncode)
    if act in ("describe", "keep", "hackathon"):
        if not os.path.isfile(os.path.join(UNIT_DIR, u)):
            sys.exit(f"No server called {a.name}. See yours: box serve ls")
        meta = serve_meta(a.name)
        if act == "keep":
            v = (a.cmd or [""])[0]
            if v not in ("on", "off"):
                sys.exit(f"usage: box serve keep {a.name} on|off   (on: nothing stops it automatically)")
            meta["keep"] = v == "on"
            if meta["keep"]:
                meta["importance"], meta["hackathon"] = "important", ""
        elif act == "hackathon":
            v = (a.cmd or [""])[0]
            if v not in ("pause", "keep"):
                sys.exit(f"usage: box serve hackathon {a.name} pause|keep   (pause: stopped while hackathon mode is on, "
                         "started again when it ends)")
            if v == "pause" and meta.get("keep"):
                sys.exit(f"{a.name} is marked keep running, so hackathon mode never pauses it. Turn that off first: "
                         f"box serve keep {a.name} off")
            meta["hackathon"] = "pause" if v == "pause" else ""
        else:
            o, _ = serve_opts(a.cmd or [])
            if o.about is not None:
                meta["about"] = o.about.strip()
            if o.project is not None:
                meta["project"] = o.project.strip()
            if o.url is not None:
                meta["url"] = o.url.strip()
            if o.important or o.safe_to_stop:
                meta["importance"] = "important" if o.important else "safe-to-stop"
            if o.keep_running or o.no_keep_running:
                meta["keep"] = bool(o.keep_running)
            if o.hackathon_pause or o.no_hackathon_pause:
                meta["hackathon"] = "pause" if o.hackathon_pause and not meta.get("keep") else ""
            if not meta.get("about"):
                sys.exit(f'box serve describe {a.name} --about "what it does, in one plain sentence" '
                         "[--important|--safe-to-stop] [--keep-running|--no-keep-running] [--hackathon-pause|"
                         "--no-hackathon-pause] [--project P] [--url URL]")
            if not meta.get("by"):
                meta.update({k: v for k, v in serve_creator().items() if k != "by" or not meta.get("by")})
        _rewrite_meta(a.name, meta)
        print(server_line({"name": a.name, "state": next((s["state"] for s in list_services() if s["name"] == a.name),
                                                         "stopped")}, serve_meta(a.name), sb.tailscale_ip4() or ""))
        return
    if act == "logs":
        os.execvp("journalctl", ["journalctl", "--user", "-u", u, "-n", "200", "--no-pager"]
                  + (["-f"] if a.follow else []))
    if act == "rm":
        sctl("disable", "--now", u)
        try:
            os.unlink(os.path.join(UNIT_DIR, u))
        except FileNotFoundError:
            pass
        note_applied(u, None)
        sctl("daemon-reload")
        print(f"removed {a.name}")
        return
    if act in PORTAL_SERVER_OPS:  # stop keeps it off across reboots; start/restart turn it back on for good
        if act == "stop" and serve_meta(a.name).get("keep") and "--force" not in (a.cmd or []):
            sys.exit(f"{a.name} is marked keep running. Stop it only if its owner asked: box serve stop {a.name} --force")
        r = _serve_op(act, u)
        if r.returncode:
            sys.exit(f"box serve {act} {a.name}: " + (r.stderr or r.stdout or "failed").strip()[-300:])
        print(f"{a.name}: " + {"stop": "stopped (stays off across reboots until `box serve start`)",
                                 "start": "started", "restart": "restarted"}[act])
        return
    sys.exit(sctl(act, u).returncode)


# ---------- clean ----------

def cmd_clean(a):
    """The weekly safe cleanup (lib/sbweekly.py) for this account, on demand. Never touches ~/keep, git repos,
    ~/.claude, ~/.codex, ~/.t3, Docker volumes, running containers or images in use."""
    import sbweekly
    rep = sbweekly.run_user(sbweekly.plan_from(CFG, a.dry_run, sb.disk_low(CFG)))
    if a.json:
        print(json.dumps(rep))
        return
    if a.verbose:
        for d in rep["deleted"]:
            print(f"{'would delete' if a.dry_run else 'deleted'} {sb.size_text(d['bytes']):>8}  {d['path']}  ({d['reason']})")
    else:
        for line in sbweekly.summarize(rep["deleted"], a.dry_run, sb.human):
            print(line)
    if not rep["deleted"]:
        print("Nothing to clean.")
    print(f"total: {sb.size_text(rep['freed'])}" + (" (dry run: nothing was deleted)" if a.dry_run else ""))


def cmd_weekly_clean(a):
    """The janitor's weekly pass for this account (root runs it as us; plan on stdin, report on stdout)."""
    import sbweekly
    json.dump(sbweekly.run_user(stdin_json("_weekly-clean")), sys.stdout)


# ---------- restore (archived projects) ----------

def vulns_view(rep, me, admin):
    """Findings grouped per installed package, the worst first; someone other than the owner sees the machine's own
    tools and theirs. [{name, version, eco, severity, exploited, ids, fixed, where: [(owner, tool, hint)]}]"""
    import sbvulns
    rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "UNKNOWN": 4}
    groups = {}
    for f in rep.get("findings") or []:
        used = [(o, t) for o, t in f.get("used_by") or [] if admin or o in ("machine", me)]
        if not used:
            continue
        g = groups.setdefault((f["eco"], f["name"], f["version"]), {
            "eco": f["eco"], "name": f["name"], "version": f["version"], "severity": f["severity"],
            "exploited": False, "elsewhere": "", "ids": [], "fixed": [], "where": {}})
        g["exploited"] |= bool(f.get("exploited"))
        g["elsewhere"] = g["elsewhere"] or f.get("exploited_elsewhere") or ""
        if rank.get(f["severity"], 4) < rank.get(g["severity"], 4):
            g["severity"] = f["severity"]
        g["ids"].append(next((x for x in [f["id"], *(f.get("aliases") or [])] if str(x).startswith("CVE-")), f["id"]))
        g["fixed"] = sorted(set(g["fixed"]) | set(f.get("fixed") or []), key=sbvulns.vkey)
        for o, t in used:
            g["where"][(o, t)] = sbvulns.fix_hint(f, o, t)
    out = []
    for g in groups.values():
        g["where"] = [(o, t, h) for (o, t), h in sorted(g["where"].items())]
        g["ids"] = sorted(set(g["ids"]))
        out.append(g)
    out.sort(key=lambda g: (not g["exploited"], rank.get(g["severity"], 4), g["name"]))
    return out


def cmd_vulns(a):
    """Known security holes in the coding agents, the machine's global tools and the accounts' own global tools,
    from the nightly check (sharedbox-tools vulns: OSV.dev + CISA's list of holes being exploited right now)."""
    rep = sb.read_json(os.path.join(sb.STATE_DIR, "vulns.json"), {}) or {}
    admin = ME.pw_name in sb.admin_users(CFG)
    rows = vulns_view(rep, ME.pw_name, admin)
    if a.json:
        print(json.dumps({"checked": rep.get("checked"), "ok": rep.get("ok"), "error": rep.get("error", ""),
                          "packages": rep.get("packages"), "holes": rows}))
        return
    if not rep:
        print("No security check has run on this machine yet; it runs every night after the tools update.")
        return
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(rep.get("checked") or 0))
    print(f"Security check of installed tools, {when}: {rep.get('packages', '?')} packages, "
          f"{len(rows)} with known holes" + ("" if rep.get("ok", True) else f" (last try failed: {rep.get('error')})"))
    shown = rows if a.all else [r for r in rows if r["exploited"] or r["severity"] in ("CRITICAL", "HIGH")]
    for r in shown[:a.limit]:
        tag = "EXPLOITED NOW" if r["exploited"] else r["severity"].lower()
        print(f"\n  {r['name']} {r['version']} ({r['eco']}): {tag}, {len(r['ids'])} advisor"
              + ("y" if len(r["ids"]) == 1 else "ies") + f": {', '.join(r['ids'][:3])}"
              + (" ..." if len(r["ids"]) > 3 else ""))
        if r["elsewhere"] and not r["exploited"]:
            print(f"    attacks are reported on {r['elsewhere']}, a different program with the same bug number;"
                  " not this one")
        for o, t, h in r["where"][:4]:
            print(f"    {'machine' if o == 'machine' else o + ' (own)'}: {t}: {h}")
    rest = len(rows) - len(shown[:a.limit])
    if rest > 0:
        print(f"\n  {rest} more" + ("" if a.all else " (medium, low or unknown; --all lists them)"))


def cmd_worktrees(a):
    """The agents' leftover git worktrees and what the regular cleanup (sharedbox-janitor run) does with each
    (lib/sbclean.py): `box worktrees` lists, `box worktrees clean` removes the cleared ones now (same rules)."""
    import sbclean
    days = int(CFG.get("WORKTREE_IDLE_DAYS", "7") or 0)
    if days <= 0:
        print("Removing agents' worktrees is off on this machine.")
        return
    rows = sbclean.clean_worktrees(HOME, time.time(), days, sbclean.my_paths(), dry=a.op != "clean", report_kept=True)
    if a.json:
        print(json.dumps(rows))
        return
    gone = [r for r in rows if not r.get("kept") and not r.get("error")]
    kept = [r for r in rows if r.get("kept")]
    verb = "Removed" if a.op == "clean" else "Would remove"
    print(f"{verb} {len(gone)} of {len(rows)} agent worktrees ({sb.human(sum(r['bytes'] for r in gone))}); "
          f"kept {len(kept)}.")
    for r in gone:
        print(f"  {'removed' if a.op == 'clean' else 'remove'}  {r['path'].replace(HOME, '~')}  {sb.human(r['bytes'])}")
    for r in rows:
        if r.get("error"):
            print(f"  failed  {r['path'].replace(HOME, '~')}: {r['error']}")
    reasons = {}
    for r in kept:
        reasons.setdefault(re.sub(r"\d+", "N", r["reason"]), []).append(r)
    for why, rs in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
        print(f"  kept {len(rs):3}: {rs[0]['reason'] if len(rs) == 1 else why}")
        if a.verbose:
            for r in rs:
                print(f"           {r['path'].replace(HOME, '~')}: {r['reason']}")


def cmd_restore(a):
    import sbclean
    days = sb.cfg_int(CFG, "ARCHIVE_DAYS")
    arch = [x for x in sbclean.list_archives(HOME, days) if os.path.isdir(x["path"])]
    if not a.name:
        if a.json:
            print(json.dumps([{k: x[k] for k in ("name", "path", "archived_at", "until", "git_remote")} for x in arch],
                             indent=2))
            return
        if not arch:
            print(f"No archived projects. (Projects untouched for {CFG['PROJECT_TTL_DAYS']} days are archived here "
                  f"and kept {days} days.)")
            return
        print(f"Archived projects ({archive_until_text()}):")
        for x in arch:
            print(f"  {x['name']:<24} archived {fmt_ts(x['archived_at'])}, deleted after {fmt_ts(x['until'])}")
        return
    want = a.name.strip().rstrip("/").removeprefix("~/projects/").removeprefix("~/")
    hits = [x for x in arch if want in (x["name"], os.path.basename(x["dir"]))]
    if not hits:
        sys.exit(f"box restore: no archived project called {want!r}. `box restore` lists them.")
    x = hits[0]  # newest
    dest = os.path.join(HOME, x["name"])
    if os.path.lexists(dest):
        sys.exit(f"box restore: ~/{x['name']} exists again. Rename or remove it first, or copy what you "
                 f"need from {x['path']}")
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    os.rename(x["path"], dest)
    os.utime(dest)  # touched: the janitor gives it a fresh PROJECT_TTL_DAYS
    shutil.rmtree(x["dir"], ignore_errors=True)
    if a.json:
        print(json.dumps({"ok": True, "name": x["name"], "path": dest}))
    else:
        print(f"Restored ~/{x['name']}.")


# servers from the web page: the friend's own `box serve` units, and the group's `box shared` ones
PORTAL_SERVER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")  # never starts with "-": no option injection
PORTAL_SERVER_OPS = ("start", "stop", "restart")


def portal_server_name(name):
    """A NAME the web page may act on, or None. Same rules as unit(), minus non-ASCII and leading -/_."""
    name = name or ""
    return name if PORTAL_SERVER_RE.fullmatch(name) and name.isascii() else None


def portal_unit_port(name):
    try:
        with open(os.path.join(UNIT_DIR, f"sb-{name}.service")) as f:
            for l in f:
                if l.startswith("Environment=PORT="):
                    return l.strip().split("=", 2)[2]
    except OSError:
        pass
    return ""


def portal_own_server(name):
    """NAME if it's one of this user's own `box serve` units (a unit file we wrote), else None. Never sb-t3."""
    name = portal_server_name(name)
    if not name or name in ("t3", "t3-proxy") or not os.path.isfile(os.path.join(UNIT_DIR, f"sb-{name}.service")):
        return None
    return name


SERVER_META_OUT = ("about", "project", "by", "agent", "created", "importance", "url", "keep", "hackathon", "exec")


def portal_server_meta(name):
    m = serve_meta(name)
    return {k: m[k] for k in SERVER_META_OUT if k in m}


RUNNING_OK = os.path.join(HOME, ".sharedbox", "running-ok.json")  # {key: ts}: "still need it?" answered "keep it"
RUNNING_OK_DAYS = 7


def running_ok_keys():
    now = time.time()
    return sorted(k for k, ts in (sb.read_json(RUNNING_OK, {}) or {}).items()
                  if isinstance(ts, (int, float)) and now - ts < RUNNING_OK_DAYS * 86400)


def portal_running_ok(key):
    if not sbrunning.KEY_RE.match(str(key)):
        return {"ok": False, "error": "That isn't running any more. Refresh the page."}
    cur = {k: ts for k, ts in (sb.read_json(RUNNING_OK, {}) or {}).items()
           if isinstance(ts, (int, float)) and time.time() - ts < RUNNING_OK_DAYS * 86400}
    cur[str(key)] = int(time.time())
    os.makedirs(os.path.dirname(RUNNING_OK), mode=0o700, exist_ok=True)
    sb.write_json(RUNNING_OK, cur, mode=0o600)
    return {"ok": True, "message": f"Kept. It keeps running, and Home won't ask about it again for {RUNNING_OK_DAYS} days."}


def portal_project_keep(name):
    """Mark a project as used today, so the archive clock starts again (the janitor looks at the newest file in it)."""
    name = str(name or "").strip().strip("/")
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,99}", name):
        return {"ok": False, "error": "no such project"}
    path = os.path.join(HOME, name)
    if not os.path.isdir(path) or os.path.islink(path):
        return {"ok": False, "error": f"~/{name} isn't there any more. Refresh the page."}
    mark = os.path.join(path, ".git" if os.path.isdir(os.path.join(path, ".git")) else "", ".treehouse-kept")
    with open(mark, "w") as f:
        f.write(time.strftime("%Y-%m-%d %H:%M\n"))
    os.utime(path)
    return {"ok": True, "message": f"Kept {name}. It stays in your home folder for at least another "
                                   f"{CFG['PROJECT_TTL_DAYS']} days."}


def _serve_op(op, u):
    """server_lock is held. stop = stays off across reboots too; start/restart = on, and back after a reboot (like group servers)."""
    if op == "restart":
        r = sctl("enable", u, capture=True)
        r = r if r.returncode else sctl("restart", u, capture=True)
        if r.returncode == 0:
            note_applied(u, unit_run_lines(u))
        return r
    fresh = op == "start" and sctl("is-active", u, capture=True).stdout.strip() in ("inactive", "failed")
    r = sctl(*{"start": ("enable", "--now"), "stop": ("disable", "--now")}[op], u, capture=True)
    if fresh and r.returncode == 0:      # start leaves a running one as it is: then nothing new was applied
        note_applied(u, unit_run_lines(u))
    return r


def portal_running_stop(key, force=False):
    """Stop one item of the Running card. The key is matched against the live list again, so only this account's
    own containers and units can be named. Containers: `docker stop` (they stay stopped across reboots until started
    again); `box serve` servers: disabled + stopped; T3 (only the owner All running tab offers it): stopped,
    it starts again when the person next opens T3; other units (terminals, browsers, user services): stopped.
    A server marked keep running needs force (the page asks a second time)."""
    it = sbrunning.find(sbrunning.with_meta(sbrunning.running(ME.pw_uid, HOME), HOME), key)
    if not it:
        return {"ok": False, "error": "That isn't running any more (or it can't be stopped from here). Refresh the page."}
    kept = {"ok": False, "error": f"{it['name']} is marked keep running, so it wasn't stopped. Confirm the stop "
                                  "again if you really mean it."}
    if it.get("keep") and not force:
        return kept
    if it["stop"] == "t3":
        r = sctl("stop", it.get("unit") or "sb-t3.service", capture=True)
        if r.returncode != 0:
            return {"ok": False, "error": "Couldn't stop T3: " + (r.stderr or r.stdout or "").strip()[-300:]}
        return {"ok": True, "message": "Stopped T3. Open chats disconnected; it starts again the next time T3 is "
                                       "opened."}
    env = dict(os.environ, XDG_RUNTIME_DIR=f"/run/user/{ME.pw_uid}",
               DOCKER_HOST=os.environ.get("DOCKER_HOST") or f"unix:///run/user/{ME.pw_uid}/docker.sock")
    if it["stop"] == "containers":
        ids = [i for i in it.get("ids") or [] if re.fullmatch(r"[0-9a-f]{64}", i)]
        if not ids or not shutil.which("docker"):
            return {"ok": False, "error": "Docker isn't reachable for this account right now."}
        # restart: always would bring it back at the next reboot (docker starts it again): unless-stopped behaves
        # the same in every other way but respects this stop
        pol = subprocess.run(["docker", "inspect", "-f", "{{.Id}} {{.HostConfig.RestartPolicy.Name}}", *ids], env=env,
                             capture_output=True, text=True, timeout=60)
        always = [ln.split()[0] for ln in pol.stdout.splitlines() if ln.split()[1:] == ["always"]]
        if always:
            subprocess.run(["docker", "update", "--restart", "unless-stopped", *always], env=env, capture_output=True,
                           text=True, timeout=60)
        r = subprocess.run(["docker", "stop", "--time", "20", *ids], env=env, capture_output=True, text=True,
                           timeout=180)
        if r.returncode != 0:
            return {"ok": False, "error": f"Couldn't stop {it['name']}: " + (r.stderr or r.stdout or "").strip()[-300:]}
        n = len(ids)
        return {"ok": True, "message": f"Stopped {it['name']}" + (f" ({n} containers)" if n > 1 else "")
                + ". It stays off, reboots included, until someone starts it again."}
    unit = it.get("unit") or key[2:]
    if it["stop"] == "server":
        try:
            with server_lock(unit):
                if not force and serve_meta(unit[3:-8]).get("keep"):     # set while this waited for its turn
                    return kept
                r = _serve_op("stop", unit)
        except ServerBusy as ex:
            return {"ok": False, "error": str(ex)}
        what = f"Stopped {it['name']}. It stays off, reboots included, until you start it again under Your servers."
    else:
        r = sctl("stop", unit, capture=True)
        what = f"Stopped {it['name']}."
    if r.returncode != 0:
        return {"ok": False, "error": f"Couldn't stop {it['name']}: " + (r.stderr or r.stdout or "").strip()[-300:]}
    return {"ok": True, "message": what}
