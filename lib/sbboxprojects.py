"""Projects on all of a person's machines, `~/me`, telemetry, and the janitor's passes as this user."""

import json
import os
import pwd
import shlex
import shutil
import subprocess
import sys
import time

import sbcommon as sb
from sbboxcore import CFG, HOME, ME, STATUS_FILE, emit, fed_ssh, me_box, projects_peers, read_secret, user_env
from sbboxask import admin_request, shared_request
from sbboxserve import list_services, portal_project_keep
from sbboxrules import drop_build_throttle, own_rules_sync, rule_notices, sync_agent_files, sync_hooks


def projects_remote(dest, req):
    """Run `box _projects-here` on another machine as this person, at low priority. Its answer, or an error."""
    import sbprojects
    try:
        r = fed_ssh(dest, shlex.join([*sbprojects.NICE, "box", "_projects-here"]), json.dumps(req),
                    timeout=sbprojects.PEER_TIMEOUT)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "That machine took too long to answer; trying again at the next sync."}
    except OSError as ex:
        return {"ok": False, "error": str(ex)[:200]}
    if "invalid choice" in r.stderr and "_projects-here" in r.stderr:
        return {"ok": False, "error": "That machine needs a treehouse update first."}
    if r.returncode == 255:
        return {"ok": False, "error": ("Not connected yet. Your machines connect to each other by themselves within a few minutes; "
                                      "if this stays for a day, the owner can fix it.")}
    try:
        return json.loads((r.stdout.strip().splitlines() or ["{}"])[-1])
    except ValueError:
        return {"ok": False, "error": "No answer: " + (r.stderr.strip().splitlines() or ["?"])[-1][:150]}


def projects_t3_add(path, name):
    """Add a copy to this person's T3 here (`t3 project add`): (ok, why not). An existing project counts as done."""
    if not shutil.which("t3", path=user_env()["PATH"]):
        return False, "T3 isn't installed on this machine."
    try:
        r = subprocess.run(["t3", "project", "add", "--title", name, path], env=user_env(), capture_output=True,
                           text=True, errors="replace", timeout=120, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as ex:
        return False, type(ex).__name__
    if r.returncode == 0 or "already exists" in (r.stdout + r.stderr):
        return True, ""
    import sbprojects
    return False, sbprojects.last_line(r.stderr or r.stdout, 120)


def projects_ago(ts):
    if not ts:
        return "never"
    m = int((time.time() - ts) // 60)
    return "just now" if m < 1 else f"{m} min ago" if m < 60 else f"{m // 60} h ago" if m < 2880 else f"{m // 1440} days ago"


def cmd_projects(a):
    import sbprojects
    if a.op == "keep":  # "moves to the archive soon" -> Keep it
        if not a.name:
            sys.exit("usage: box projects keep NAME")
        return emit(portal_project_keep(a.name), a.json)
    peers = projects_peers()
    if a.op == "everywhere":
        if not a.name or a.state not in ("on", "off"):
            sys.exit("usage: box projects everywhere NAME on|off")
        ok, msg = sbprojects.set_choice(HOME, a.name, a.state == "on")
        if a.json:
            print(json.dumps({"ok": ok, "message" if ok else "error": msg}))
        else:
            print(msg if ok else f"box projects: {msg}", file=sys.stdout if ok else sys.stderr)
        if ok and not peers:
            print("(this is the only box right now, so there's nowhere to copy it yet)", file=sys.stderr)
        elif ok and a.state == "on" and not a.json:
            print("to copy it now instead: box projects sync")
        sys.exit(0 if ok else 1)
    if a.op == "sync":
        if not peers:
            sys.exit("box projects sync: this is the only box; nothing to sync")
        out = sbprojects.sync(HOME, peers, projects_remote, force=True)
        if a.json:
            print(json.dumps(sbprojects.summary(HOME, peers) | {"ran": out["ran"]}))
            return
        if not out["ran"]:
            print("nothing chosen yet: box projects everywhere NAME on")
        for b, line in out["boxes"].items():
            print(f"{b}: {line}")
        return
    s = sbprojects.summary(HOME, peers)
    if a.json:
        print(json.dumps(s))
        return
    if not peers:
        print("this is your only box, so there's nowhere to copy projects to yet.")
    for r in s["projects"]:
        if not r["available"]:
            print(f"  {r['name']:<24} not available: {r['why']}")
            continue
        print(f"  {r['name']:<24} {'on all machines' if r['everywhere'] else 'only here'}")
        for b, v in r["boxes"].items():
            print(f"      {b}: {v['state']}" + (f" ({v['note']})" if v.get("note") else "")
                  + ("" if v["state"] in ("waiting", "error") or v.get("t3") else "; not in T3 there"))
    for b, v in s["boxes"].items():
        print(f"last sync to {b}: {projects_ago(v['last_sync'])}" + (f" ({v['error']})" if v["error"] else "")
              + ("  (box boxes setup)" if "SSH" in v["error"] else ""))
    if peers:
        print("choose: box projects everywhere NAME on|off   sync now: box projects sync")


def cmd_projects_sync(a):
    """The janitor's tick, as this person (already under nice/ionice): push the chosen projects when due."""
    import sbprojects
    sys.stdin.read(1 << 16)
    peers = projects_peers()
    out = sbprojects.sync(HOME, peers, projects_remote) if peers else {"ok": True, "ran": False}
    print(json.dumps({"ok": True, "ran": bool(out.get("ran"))}))


def cmd_me(a):
    """~/me: your own searchable history of every agent session on all your machines (lib/sbme.py)."""
    import sbme
    if a.op == "ingest":
        sbme.keep_history(HOME)
        me_key()
        out = sbme.ingest(HOME, me_box(), verbose=not a.json, more=me_more())
        print(json.dumps(out) if a.json else
              f"indexed {out['parsed']} new or changed sessions ({out['skipped']} unchanged), archived "
              f"{out['raw']['copied']} raw transcripts, {out['t3']['threads']} T3 threads, in {out['seconds']}s")
    elif a.op == "pull":
        import sbmulti
        out = sbme.pull(HOME, projects_peers(), sbmulti.SSH_OPTS)
        print(json.dumps(out) if a.json else "\n".join(f"{k}: {v}" for k, v in out.items()) or "no other machines")
    elif a.op == "import":  # a laptop's push (sbme.py push, from `box laptop setup`): its sessions, as JSON lines
        names = set(sb.boxes(CFG)) | {me_box()}
        sbme.ensure_dir(HOME)
        con = sbme.connect(sbme.db_path(HOME))
        n = sbme.import_lines(con, sys.stdin, sbme.hider(HOME), skip_boxes=names)
        con.close()
        print(json.dumps({"ok": True, "sessions": n}) if a.json else f"imported {n} sessions")
    elif a.op == "kit":  # the history code itself, for a laptop's agent to save as ~/me/sbme.py
        sys.stdout.write(sbme.kit())
    elif a.op == "move":
        import sbmemove
        import sbmulti
        peers = [sbmemove.Peer(n, d, sbmulti.SSH_OPTS, a.account) for n, d in sorted(projects_peers().items())]
        try:
            said = (sbmemove.remove(HOME, me_who(), peers, a.account, a.yes) if a.remove_original else
                    sbmemove.move(HOME, me_box(), me_who(), peers, a.check, a.links, a.account, a.again,
                                  say=lambda t: print(t, file=sys.stderr, flush=True)))
            emit({"ok": True, "message": said}, a.json)
        except sbmemove.Stop as e:
            emit({"ok": False, "error": str(e)}, a.json)
    elif a.op == "clean":
        sbme.ensure_dir(HOME)
        me_key()
        os.nice(10)
        try:
            out = sbme.clean(HOME, swap=not a.check, say=lambda t: print(t, file=sys.stderr, flush=True))
        except (RuntimeError, TimeoutError, ValueError, OSError) as e:
            sys.exit(f"box me clean: {e}. The database is as it was; raw copies cleaned so far stay clean.")
        if a.json or out.get("nothing"):
            print(json.dumps(out) if a.json else "nothing saved yet")
        else:
            n = sum(out["hidden"].values())
            raw = out.get("raw") or {"changed": 0, "errors": 0}
            print(f"{'would hide' if a.check else 'hid'} {n} places in {out['sessions']} sessions: "
                  + (", ".join(f"{v} {k}" for k, v in sorted(out["hidden"].items(), key=lambda x: -x[1])) or "none")
                  + f". Raw copies: {raw['changed']} had secrets. Nothing else changed: every row was compared.")
            if raw["errors"]:
                sys.exit(f"{raw['errors']} raw copies could not be read or written: run it again")
    elif a.op == "hidden":
        rows = sbme.hidden(HOME)
        if a.json:
            print(json.dumps(rows))
        elif not rows:
            print("nothing hidden so far")
        day = lambda t: time.strftime("%Y-%m-%d", time.localtime(t)) if t else "?"  # noqa: E731
        for r in [] if a.json else rows:
            print(f"{r['tag']}  {r['kind']:<18} last seen {day(r['last'])}  {r['times']:>4} times in {r['sessions']} sessions on "
                  f"{', '.join(r['machines'])} ({', '.join(r['projects'])})" + (f"  in use: {r['held']}" if r["held"] else ""))
    elif a.op == "stats":
        out = sbme.stats(HOME)
        if a.json or not out.get("exists"):
            print(json.dumps(out) if a.json else "no ~/me/agents.db yet: run `box me ingest`")
        else:
            print(f"{out['path']}: {out['size_mb']} MB, {out['sessions']} sessions, {out['messages']} messages, "
                  f"{out['thinking']} reasoning, {out['tool_calls']} tool calls ({out['full_tool_io']} with full "
                  f"input/output), {out['first']} .. {out['last']}; raw transcripts: {out['raw_mb']} MB")
            for k, v in out["by_box_agent"].items():
                print(f"  {k}: {v}")
    elif a.op == "search":
        if not a.args:
            sys.exit("usage: box me search WORDS [--thinking] (SQLite FTS5 syntax: machina AND rules, "
                     "\"exact phrase\", gast*)")
        try:
            rows = sbme.search(HOME, " ".join(a.args), a.limit, thinking=a.thinking)
        except Exception as e:  # noqa: BLE001 - bad FTS syntax: say so
            sys.exit(f"box me search: {e}")
        if a.json:
            print(json.dumps(rows))
        for r in ([] if a.json else rows):
            print(f"{r[0]}  {r[1]} {r[2]} {r[3]}  {r[4][:50]}\n    {' '.join(r[5].split())}")
    elif a.op == "sql":
        if not a.args:
            sys.exit("usage: box me sql \"SELECT ...\" (read-only; tables in ~/me/AGENTS.md, examples in ~/me/queries.md)")
        try:
            cols, rows = sbme.sql(HOME, " ".join(a.args))
        except Exception as e:  # noqa: BLE001
            sys.exit(f"box me sql: {e}")
        if a.json:
            print(json.dumps([dict(zip(cols, r)) for r in rows]))
        else:
            print("\t".join(cols))
            for r in rows:
                print("\t".join("" if v is None else str(v) for v in r))


def me_key():
    """One tag key for hidden secrets on all of this person's machines (sbme.agree_key)."""
    import sbme
    import sbmulti
    sbme.ensure_dir(HOME)
    return sbme.agree_key(HOME, sbme.ssh_key_asks(projects_peers().values(), sbmulti.SSH_OPTS))


def me_more():
    """Other homes of this account whose agent sessions belong in ~/me too (ME_MORE_HOMES, sbme.more_homes)."""
    import sbme
    return sbme.more_homes(HOME, CFG.get("ME_MORE_HOMES"))


def me_who():
    """Whose ~/me this is. An admin may have two accounts here: which one is meant is theirs to say (sbmemove.target)."""
    import sbfed
    admins = {p.pw_name for p in pwd.getpwall()} & set(sb.admin_users(CFG))
    return {"main": sbfed.role(CFG) == "primary", "account": ME.pw_name,
            "accounts": sorted(admins) if ME.pw_name in admins else [ME.pw_name]}


def cmd_me_move(a):
    """Another of this person's machines copies its ~/me here (sbmemove.answer)."""
    import sbmemove
    try:
        print(json.dumps(sbmemove.answer(HOME, me_who(), a.op, a.arg)))
    except OSError as e:
        print(json.dumps({"ok": False, "error": str(e)}))


def cmd_me_key(a):
    """Another of this person's machines asks for the tag key (sbme.agree_key). Never printed to a terminal."""
    import sbsecrets
    if sys.stdout.isatty():
        sys.exit("box _me-key is for your other machines")
    print(json.dumps(sbsecrets.load_key(os.path.join(HOME, "me"))))


ME_TICK_BUDGET = 540   # s; the janitor gives a pass 900: a long first backfill stops here and continues next tick


def cmd_me_tick(a):
    """The janitor's tick, as this person (already under nice/ionice): keep history forever, index new transcripts
    every ~15 minutes and copy in what the other machines indexed."""
    import sbme
    sys.stdin.read(1 << 16)
    ran = False
    if sbme.due(HOME):
        sbme.keep_history(HOME)
        me_key()
        more = me_more()
        for home in more:
            sbme.keep_history(home)
        sbme.ingest(HOME, me_box(), budget=ME_TICK_BUDGET, more=more)
        peers = projects_peers()
        if peers:
            import sbmulti
            sbme.pull(HOME, peers, sbmulti.SSH_OPTS)
        try:
            own_rules_sync(peers)
        except Exception as e:  # noqa: BLE001 - the rules copy never stops the history pass
            print(f"rules: {e!r}", file=sys.stderr)
        ran = True
    try:
        telemetry_tick()
    except Exception as e:  # noqa: BLE001 - telemetry never stops the history pass
        print(f"telemetry: {e!r}", file=sys.stderr)
    print(json.dumps({"ok": True, "ran": ran}))


def cmd_me_export(a):
    """Another of this person's boxes pulls the sessions this machine indexed (`box me pull`), as JSON lines."""
    import sbme
    if not os.path.exists(sbme.db_path(HOME)):
        if a.parts:
            print()          # nothing indexed yet: an empty list, which is an answer
        return
    if a.parts:
        sbme.export_parts(HOME, a.since, me_box(), sys.stdin, sys.stdout)
        return
    for line in sbme.export_since(HOME, a.since, me_box()):
        print(line)


def telemetry_source(a):
    """(path, label) of the telemetry this command reads: ~/me/telemetry.db with --fleet (what `box telemetry pull`
    copied from every machine), else this machine's file (everything for the owner, your own rows otherwise)."""
    import sbtelemetry
    if getattr(a, "fleet", False):
        p = sbtelemetry.fleet_path(ME.pw_dir)
        if not os.path.exists(p):
            sys.exit("no fleet copy yet: run `box telemetry pull` first")
        return p, "all your machines"
    p, scope = sbtelemetry.readable_db(sb.STATE_DIR, ME.pw_name)
    if not p:
        sys.exit(f"box telemetry: {scope}")
    return p, ("this machine" if scope == "all" else "this machine (your own rows plus box-wide ones)")


TELEMETRY_USAGE = """usage: box telemetry [--hours N] [--box NAME] [--fleet] [--json]   the last 24 h: worst moments and why
       box telemetry patterns [--days N] [--box NAME] [--fleet] [--json]   built-in detectors
       box telemetry sql "SELECT ..." [--fleet] [--json]               read-only SQL (tables: box help telemetry)
       box telemetry pull [--json]                    copy every machine's telemetry you may read into ~/me/telemetry.db
       box telemetry usage [on|off|now] [--json]      your Claude plan usage (on: checked every ~10 min, box msg at
                                                      80% and 90%)
       box telemetry info [--json]                    which file you read, its size and time span"""


def cmd_telemetry(a):
    """Box telemetry (lib/sbtelemetry.py): what this machine was doing minute by minute, kept for a year in roll-ups."""
    import sbtelemetry
    op, args = a.op, a.args
    if op == "summary":
        path, label = telemetry_source(a)
        res = sbtelemetry.read(path, lambda con: sbtelemetry.summary(con, a.hours, a.box))
        print(json.dumps(res, default=str) if a.json else sbtelemetry.render_summary(res))
    elif op == "patterns":
        path, label = telemetry_source(a)
        res = sbtelemetry.read(path, lambda con: sbtelemetry.patterns(con, a.days, a.box))
        print(json.dumps(res, default=str) if a.json else sbtelemetry.render_patterns(res))
    elif op == "sql":
        if not args:
            sys.exit('usage: box telemetry sql "SELECT ..." (read-only; tables and examples: box help telemetry)')
        path, _ = telemetry_source(a)
        try:
            cols, rows = sbtelemetry.sql(path, " ".join(args))
        except Exception as e:  # noqa: BLE001 - a bad query: say why
            sys.exit(f"box telemetry sql: {e}")
        if a.json:
            print(json.dumps([dict(zip(cols, r)) for r in rows]))
        else:
            print("\t".join(cols))
            for r in rows:
                print("\t".join("" if v is None else str(v) for v in r))
    elif op == "pull":
        import sbmulti
        local, _ = sbtelemetry.readable_db(sb.STATE_DIR, ME.pw_name)
        sbme_dir()
        out = sbtelemetry.pull(ME.pw_dir, local, projects_peers(), sbmulti.SSH_OPTS,
                               max_mb=2 * sbtelemetry.cfg_num(CFG, "TELEMETRY_MAX_MB", 1024))
        print(json.dumps(out) if a.json else "\n".join(f"{k}: {v}" for k, v in out.items()) or "nothing to pull")
    elif op == "usage":
        sub = args[0] if args else "status"
        if sub not in ("status", "on", "off", "now"):
            sys.exit("usage: box telemetry usage [on|off|now]")
        sbme_dir()
        if sub in ("on", "off"):
            sbtelemetry.usage_set(ME.pw_dir, sub == "on")
        res = {"on": sbtelemetry.usage_on(ME.pw_dir)}
        if sub in ("on", "now"):
            res |= sbtelemetry.poll_usage(ME.pw_dir, ME.pw_name, me_box(), notify=telemetry_notify, force=True)
        if a.json:
            print(json.dumps(res))
            return
        print(f"Plan usage checks: {'on (every ~10 minutes, box msg at 80% and 90%)' if res['on'] else 'off'}")
        for k, w in (res.get("windows") or {}).items():
            print(f"  {k}: {w['utilization']:.0f}% (resets {w['resets_at'] or '?'})")
        if res.get("error"):
            print(f"  {res['error']}")
        if sub == "status" and not res["on"]:
            print("Turn on: box telemetry usage on")
    elif op == "info":
        path, label = telemetry_source(a)

        def info(con):
            q = lambda s: con.execute(s).fetchone()[0]  # noqa: E731
            return {"path": path, "reads": label, "size_mb": round(os.path.getsize(path) / 1e6, 1),
                    "boxes": sbtelemetry.boxes_in(con), "minute_rows_from": q("SELECT min(ts) FROM samples"),
                    "hourly_rows_from": q("SELECT min(ts) FROM samples_hourly"), "events": q("SELECT count(*) FROM events")}
        res = sbtelemetry.read(path, info)
        if a.json:
            print(json.dumps(res))
            return
        when = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t)) if t else "-"  # noqa: E731
        print(f"{res['path']} ({res['reads']}): {res['size_mb']} MB, boxes {', '.join(res['boxes']) or '-'}, "
              f"minute rows since {when(res['minute_rows_from'])}, hourly since {when(res['hourly_rows_from'])}, "
              f"{res['events']} events\n")
        print(TELEMETRY_SCHEMA)
    else:
        sys.exit(TELEMETRY_USAGE)


# `box telemetry info`: the tables, read before writing SQL (kept out of `box help telemetry` to keep it short)
TELEMETRY_SCHEMA = """Tables (unix-time `ts`; minute rows kept 14 days, `*_hourly` roll-ups and `events` ~400 days):
- `samples` one per minute: load1/5/15, ncpu, cpu_pct, iowait_pct, steal_pct, procs, procs_running, procs_blocked,
  psi_cpu, psi_mem, psi_mem_full, psi_io, psi_io_full (% of the minute something waited / everything was blocked),
  mem_total_mb, mem_used_mb (really in use: total minus available), mem_avail_mb, mem_anon_mb, mem_cache_mb
  (reclaimable cache), mem_shmem_mb, swap_total_mb, swap_used_mb, swap_in_mb/swap_out_mb (per minute), majfaults,
  oom_kills (kernel kills that minute), disk_total_gb/disk_free_gb (of /), temp_max_c, cpu_mhz, throttles
  (thermal throttle events), collect_ms.
- `slices` per account (user-UID.slice, `user`) and system slice (`user` = ''): cpu_pct (100 = one core), mem_mb
  (real: anon + shmem + kernel), cache_mb, swap_mb, pids, psi_mem, psi_mem_full, oom_kills, mem_high_events,
  mem_max_events (times it hit its memory limit).
- `procs` the top processes each minute by CPU and by memory: user, pid, name (comm, plus an allowlisted tool for
  interpreters such as `python3 pytest`), cpu_pct, rss_mb, age_s.
- `agents` one row per running agent session per minute: user, agent (claude, codex, opencode, gemini,
  antigravity...), pid, started, cpu_pct/rss_mb (the agent itself), tree_cpu_pct/tree_rss_mb/tree_procs (with
  everything it started: builds, tests, servers).
- `containers` Docker containers per minute: user ('' = the system Docker), id, name, cpu_pct, mem_mb, peak_mb.
- `disks` (mount, dev, total_gb, free_gb), `diskio` (dev, read_mb, write_mb, util_pct per minute).
- `events` (ts, kind, user, unit, detail, value): oom_kill (kernel; detail = process, value = MB), earlyoom_kill,
  oomd_kill, unit_oom, unit_failed (detail = result), unit_restart (value = restart counter), boot (detail = clean,
  unclean, watchdog, panic or unknown: how the previous boot ended; value = seconds it was down), sample_gap (no
  samples for value seconds: the machine stalled), container_start, container_stop (value = peak MB), hung_task,
  disk_error, net_guard (network self-recovery: unit = reconfigure, restart, usb_reset, reboot, reboot_blocked,
  recovered, wifi_fix, wifi_setup[_failed]; value = seconds the network had been down; detail = why and each link),
  t3_asleep / t3_restarted / t3_moved (+ `_failed`; user's T3 went to sleep, restarted onto the machine's version,
  moved off t3code.service; detail = version, value = idle minutes).
- Roll-ups: `samples_hourly` (n, avg and `_max` of each gauge, sums of swap_in_mb, swap_out_mb, majfaults,
  oom_kills, throttles; min disk_free_gb), `slices_hourly` (cpu_pct, cpu_pct_max, mem_mb, mem_mb_max, cache_mb,
  swap_mb_max, pids_max, psi_mem, psi_mem_max, psi_mem_full_max, oom_kills, mem_high_events, mem_max_events),
  `agents_hourly` (sessions = average running, sessions_max, cpu_s, tree_cpu_s, rss_mb_max, tree_rss_mb_max),
  `procs_hourly` (per user + name: n, cpu_s, cpu_pct_max, rss_mb_max), `containers_hourly`, `disks_hourly`,
  `diskio_hourly`. Rows from before telemetry started came from the older health samples (memory estimated from a
  percentage, account memory including cache).
Example queries:
- Worst memory minutes this week: `SELECT datetime(ts,'unixepoch','localtime'), mem_used_mb, psi_mem, psi_mem_full
  FROM samples WHERE ts > strftime('%s','now','-7 days') ORDER BY psi_mem_full DESC, psi_mem DESC LIMIT 20`
- Who used the most memory, per day: `SELECT date(ts,'unixepoch','localtime') AS day, user, max(mem_mb_max) FROM
  slices_hourly WHERE user != '' GROUP BY day, user ORDER BY day DESC, 3 DESC`
- What was running just before a restart: `SELECT * FROM procs WHERE ts BETWEEN (SELECT max(ts) FROM events WHERE
  kind='boot') - 900 AND (SELECT max(ts) FROM events WHERE kind='boot') ORDER BY ts DESC, rss_mb DESC`
- Agent CPU-hours per account and agent, last 30 days: `SELECT user, agent, round(sum(tree_cpu_s)/3600, 1) FROM
  agents_hourly WHERE ts > strftime('%s','now','-30 days') GROUP BY 1, 2 ORDER BY 3 DESC`
- Crash loops: `SELECT unit, user, count(*) FROM events WHERE kind IN ('unit_failed','unit_restart') GROUP BY 1, 2
  ORDER BY 3 DESC`"""


def sbme_dir():
    import sbme
    sbme.ensure_dir(ME.pw_dir)


def telemetry_notify(title, text):
    """A plan-usage alert to yourself: your inbox (`box msg`), which Telegram relays when you linked it."""
    shared_request({"action": "msg", "to": [ME.pw_name], "title": title[:60], "level": "high",
                    "brief": {"context": text, "via": "telemetry"}}, 30)


def cmd_telemetry_export(a):
    """Another of your machines pulls the telemetry you may read here (`box telemetry pull`), as JSON lines."""
    import sbtelemetry
    path, _ = sbtelemetry.readable_db(sb.STATE_DIR, ME.pw_name)
    if not path:
        return
    con = sbtelemetry.open_ro(path)
    try:
        for line in sbtelemetry.export(con, a.since, a.raw_since):
            print(line)
    finally:
        con.close()


def telemetry_tick():
    """Part of the janitor's tick, as this person: plan usage when on, and an hourly copy of every machine's
    telemetry into ~/me/telemetry.db."""
    import sbtelemetry
    if sbtelemetry.usage_on(ME.pw_dir):
        sbtelemetry.poll_usage(ME.pw_dir, ME.pw_name, me_box(), notify=telemetry_notify)
    local, _ = sbtelemetry.readable_db(sb.STATE_DIR, ME.pw_name)
    peers = projects_peers()
    if (local or peers) and sbtelemetry.pull_due(ME.pw_dir):
        import sbmulti
        sbtelemetry.pull(ME.pw_dir, local, peers, sbmulti.SSH_OPTS,
                         max_mb=2 * sbtelemetry.cfg_num(CFG, "TELEMETRY_MAX_MB", 1024))


def cmd_projects_here(a):
    """Another of this person's boxes asks for its chosen projects here (clone / fast-forward, never more)."""
    import sbprojects
    try:
        req = json.loads(sys.stdin.read(1 << 20) or "{}")
    except ValueError:
        req = {}
    print(json.dumps(sbprojects.apply_all(HOME, req, t3_add=projects_t3_add)))


def cmd_cache_pass(a):
    """The janitor's pass for the owner's own accounts: stale caches only (see sbclean.run_cache_pass)."""
    import sbclean
    json.dump(sbclean.run_cache_pass(json.load(sys.stdin)), sys.stdout)


def cmd_scratch_pass(a):
    """The janitor tick (hourly): this account's agent scratch in /tmp nothing changed for hours (sbclean)."""
    import sbclean
    json.dump(sbclean.run_scratch_pass(json.load(sys.stdin)), sys.stdout)


def cmd_pass(a):
    import sbclean
    plan = json.load(sys.stdin)
    rep = sbclean.run_pass(plan)
    rep["services"] = list_services()
    status = {"measured": int(time.time()), "disk": plan.get("usage"),
              "budget": plan.get("budget"), "over_budget": plan.get("over"),
              "over_budget_deadline": plan.get("over_deadline"),
              "projects": rep["projects"], "services": rep["services"],
              "archives": rep.get("archives", []), "last_archived": rep.get("archived", []),
              "last_deleted": rep["deleted"][-20:]}
    if not plan.get("dry_run"):
        os.makedirs(os.path.dirname(STATUS_FILE), exist_ok=True)
        sb.write_json(STATUS_FILE, status, mode=0o600)
        try:
            drop_build_throttle()
        except OSError:
            pass
        sync_agent_files(rule_notices(plan.get("box"), status))
        sync_hooks()
    json.dump(rep, sys.stdout)


def cmd_telegram(a):
    """Phone alerts (the Account tab's Telegram row) and, for the owner, the machine's bot (Settings tab)."""
    op = a.op or "status"
    if op in ("setup", "off"):
        if ME.pw_name not in sb.admin_users(CFG):
            sys.exit("only the owner sets up the machine's Telegram bot")
        req = {"action": "telegram-setup", "op": "off"} if op == "off" else {
            "action": "telegram-setup", "token": read_secret("Bot token from @BotFather: ").strip()[:200]}
        res = admin_request(req, 60)
        if op == "off" and res.get("ok"):
            res.setdefault("message", "Telegram is off. Everyone's phone connections are kept and work again when it's back on.")
        return emit(res, a.json)
    req = {"action": "telegram", "op": op}
    if op == "notify":
        if a.level not in ("all", "important", "off"):
            sys.exit("box telegram notify all|important|off")
        req["level"] = a.level
    res = shared_request(req, 60)
    if op == "status" and res.get("ok"):
        if not res.get("ready"):
            text = ("Telegram isn't set up on this machine yet. "
                    + ("Set it up: make a bot with @BotFather, then `box telegram setup` (token on stdin)."
                       if ME.pw_name in sb.admin_users(CFG) else "The owner turns it on."))
        elif res.get("linked"):
            text = (f"Telegram connected ({res.get('handle') or 'linked'}) to @{res.get('bot')}, "
                    f"notify: {res.get('notify') or 'all'}.")
        else:
            text = f"Telegram is available (@{res.get('bot')}) but not connected: `box telegram link`."
        return emit(res, a.json, text)
    if op == "link" and res.get("ok"):
        return emit(res, a.json, f"Open this link on the phone with Telegram and press Start (it works once):\n"
                                 f"{res['url']}\nThen `box telegram status` shows it connected.")
    emit(res, a.json)


def cmd_teammates(a):
    """Let a teammate's agents work in your T3 (the Account tab's teammates card): ls, allow NAME, stop NAME."""
    op = {"ls": "list", "allow": "grant", "stop": "revoke"}[a.op or "ls"]
    req = {"action": "t3-team", "op": op}
    if op != "list":
        if not a.name:
            sys.exit(f"box teammates {a.op} NAME")
        req["to"] = a.name
    if op == "grant":
        req["access"] = a.access
    res = shared_request(req, 240)
    if op == "list" and res.get("ok") and not a.json:
        grants = res.get("grants") or []
        for g in grants:
            print(f"  {g.get('to')}'s agents can work in your T3 (since {g.get('since') or '?'})")
        if not grants:
            print("No teammate's agents can work in your T3.")
        print("Teammates: " + (", ".join(res.get("people") or []) or "none") + "\nAccess levels: "
              + ", ".join(f"{k} ({v})" for k, v in (res.get("access") or {}).items()))
        return
    emit(res, a.json)
