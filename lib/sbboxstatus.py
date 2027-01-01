"""`box status`, `box hackathon`, `box swarm`, `box backup`, `box reboot`."""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

import sbcommon as sb
import sbrunning
from sbboxcore import (
    CFG, HOME, ME, REBOOT_BACK, STATUS_FILE, archive_until_text, fed_ssh, fmt_ts, is_friend, machine_name,
    my_limits, ports, projects_peers, size_text, user_env)
from sbboxask import admin_request, auto_issues
from sbboxshell import eager_nvm_files
from sbboxagents import other_notices
from sbboxserve import broken_services


def gather(sample=0.5):
    """sample: seconds to measure CPU over. Session start (every agent session waits for it) uses a short one;
    throttling there also comes from the kernel's own 10-second pressure average, so nothing is missed."""
    st = sb.read_json(STATUS_FILE, {}) or {}
    cg = sb.read_cgroup(sb.slice_path(ME.pw_uid))
    if cg:  # sample CPU over a short window
        time.sleep(sample)
        cg2 = sb.read_cgroup(sb.slice_path(ME.pw_uid))
        dt = cg2["t"] - cg["t"]
        cg2["cpu_pct"] = round((cg2["cpu_usec"] - cg["cpu_usec"]) / 1e6 / dt * 100) if dt else 0
        cg2["throttled"] = cg2["throttled_usec"] > cg["throttled_usec"] or cpu_pressure() > 10
        cg = cg2
    try:
        run = sbrunning.worth_mentioning(sbrunning.running(ME.pw_uid, HOME))
    except Exception:  # noqa: BLE001 - session start must never fail over this
        run = []
    return {"user": ME.pw_name, "friend": is_friend(), "ports": ports(),
            "limits": my_limits(), "live": cg,
            "box": sb.box_load(), "janitor": st, "running": run}


def undescribed_servers():
    """This account's `box serve` servers whose unit file has no X-Treehouse-About line (made before descriptions
    were asked for). Reads a few small files; never fails session start."""
    try:
        files = sorted(os.listdir(os.path.join(HOME, ".config", "systemd", "user")))
    except OSError:
        return []
    out = []
    for fn in files:
        m = re.fullmatch(r"sb-([A-Za-z0-9][A-Za-z0-9_-]{0,39})\.service", fn)
        if m and m.group(1) not in ("t3", "t3-proxy") and not sbrunning.server_meta(HOME, m.group(1)).get("about"):
            out.append(m.group(1))
    return out


def running_line(it):
    """One item for agents' session-start text: names are the account's own text, so cleaned and quoted."""
    return (f"`{sbrunning.clean(it['name'], 60)}` ({sbrunning.KIND_LABEL.get(it['kind'], it['kind']).lower()}"
            + (f", {sbrunning.clean(it['detail'], 60)}" if it.get("detail") and it["kind"] in ("database", "container")
               else "")
            + f", {sb.size_text(it['mem'])}, up {sbrunning.ago(it.get('age'))})")


def recent_oom_kills(days=2):
    """What the machine stopped for this account when memory ran out (root writes oom/USER.jsonl, 0640 root:USER,
    from the janitor tick)."""
    out = []
    try:
        with open(os.path.join(sb.STATE_DIR, "oom", f"{ME.pw_name}.jsonl")) as f:
            for line in f.readlines()[-200:]:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict) and r.get("user") == ME.pw_name and r.get("ts", 0) > time.time() - days * 86400:
                    r["what"] = sb.printable(str(r.get("what") or "a process group"))[:120]
                    out.append(r)
    except OSError:
        pass
    return out[-3:]


def cpu_pressure():
    """% of the last 10 s some of this account's processes waited for CPU (throttled at the quota, or a busy box)."""
    try:
        with open(os.path.join(sb.slice_path(ME.pw_uid), "cpu.pressure")) as f:
            return float(f.readline().split("avg10=")[1].split()[0])
    except (OSError, IndexError, ValueError):
        return 0.0


def advice(g):
    out = []
    for n in other_notices(3)[-5:]:
        out.append(f"{fmt_ts(n['ts'])}: {sb.printable(n['text'])} Tell the user if it's what they were waiting for.")
    rb = sb.reboot_info(CFG)
    if rb["postponed"]:
        out.append(f"The machine is about to REBOOT (its scheduled reboot, {rb['schedule']}). It's waiting for agents "
                   f"to finish their current turn, until {fmt_ts(rb['latest'])} at the latest. Wrap up now; don't "
                   f"start long jobs. {REBOOT_BACK}")
    elif rb["at"] and rb["why"] == "updates":
        out.append(f"The machine will REBOOT on {fmt_ts(rb['at'])} for security updates. {REBOOT_BACK}")
    elif rb["at"] and rb["at"] - time.time() < 12 * 3600:
        out.append(f"The machine will REBOOT on {fmt_ts(rb['at'])}: its scheduled reboot, {rb['schedule']}. If an agent "
                   f"is mid-turn it waits up to 2 hours. {REBOOT_BACK}")
    b = g["box"]
    live = g["live"] or {}
    used = live.get("mem_used") if live.get("mem_used") is not None else live.get("mem", 0)
    cap = live.get("mem_max") or live.get("mem_high")
    if cap and used > 0.85 * cap:
        out.append(f"You are using {sb.size_text(used)} of the {sb.size_text(cap)} this account can have. If memory runs out, "
                   "the machine stops whatever uses the most: free what you don't need (`box running`) and tell the user.")
    elif b.get("mem_avail") is not None and b["mem_avail"] < 0.1 * b["mem_total"]:
        out.append(f"The machine is nearly out of memory ({sb.size_text(b['mem_avail'])} free). Avoid starting big jobs; "
                   "`box running` shows what this account runs.")
    for k in recent_oom_kills():
        out.append(f"{fmt_ts(k['ts'])}: the machine ran out of memory and stopped {k['what']} to keep everything "
                   "else running. Tell the user in a line; start it again if it's needed, with less memory.")
    gone = broken_services()
    if gone:
        out.append("Your `box serve` service(s) " + ", ".join(f"{x['name']} (folder {x['dir']})" for x in gone)
                   + " can't start: the folder is gone. If one is still needed, `box serve rm NAME`, then `box serve "
                     "add` it again from a lasting folder; tell the user in a line.")
    try:
        from sbboxnews import step_line
        step = step_line()
    except Exception:  # noqa: BLE001 - session start must never fail over this
        step = ""
    if step:
        out.append(step)
    down = [s_["name"] for s_ in (g.get("janitor") or {}).get("services", [])
            if s_.get("state") == "failed" and s_["name"] not in {x["name"] for x in gone}]
    if down:
        out.append("Your `box serve` service(s) " + ", ".join(down) + " stopped and won't restart by themselves "
                   "(`box serve logs NAME` says why). Mention it to the user; restart or `box serve rm` them.")
    big = g.get("running")
    if big:
        out.append("Running for this user: " + "; ".join(running_line(it) for it in big[:6])
                   + (f"; and {len(big) - 6} more" if len(big) > 6 else "")
                   + ". Full list: `box running`. Don't stop these yourself; if one has been up for days and nothing "
                     "in this conversation uses it, mention it to the user.")
    try:
        bare = undescribed_servers()
    except Exception:  # noqa: BLE001 - session start must never fail over this
        bare = []
    if bare:
        out.append("Servers with no description yet: " + ", ".join(f"`{n}`" for n in bare[:5])
                   + ". People looking at the machine can't tell what they're for: when it fits the conversation, "
                     "ask the user and run `box serve describe NAME --about \"...\" --important|--safe-to-stop`.")
    j = g["janitor"]
    if j.get("over_budget") and not j.get("disk_stale"):
        out.append(f"You are OVER your disk budget. Caches and build outputs were wiped. "
                   f"Delete things you don't need, or the oldest idle, fully pushed projects will be removed "
                   f"after {fmt_ts(j['over_budget_deadline'])}." if j.get("over_budget_deadline")
                   else "You are OVER your disk budget. Free space now.")
    for p in j.get("projects", []):
        if p.get("delete_on"):
            out.append(f"Project ~/{p['name']} will be ARCHIVED on {fmt_ts(p['delete_on'])} "
                       f"(idle {p['idle_days']}d, everything pushed; then {archive_until_text()}). Touch it to keep it.")
    try:  # live from disk (a restore shows up right away); the janitor's last report otherwise
        import sbclean
        arch = [{"name": x["name"], "until": x["until"]}
                for x in sbclean.list_archives(HOME, sb.cfg_int(CFG, "ARCHIVE_DAYS")) if os.path.isdir(x["path"])]
    except (ImportError, OSError, ValueError):
        arch = j.get("archives", [])
    arch = [a for a in arch if a.get("until", 0) > time.time()]
    if arch:
        out.append("ARCHIVED projects (" + archive_until_text() + "): "
                   + ", ".join(f"{a['name']} (until {fmt_ts(a['until'])})" for a in arch[:8]) + ".")
    if b["disk_free"] < b["disk_total"] * 0.1:
        out.append("The machine's disk is almost full. Avoid large downloads.")
    try:
        slow_shell = eager_nvm_files()
    except OSError:
        slow_shell = []
    if slow_shell:
        out.append("This account's shell loads nvm the slow way (" + ", ".join("~/" + f for f in slow_shell) + "): "
                   "~100 ms added to every command agents run. Run `box tune shell` now (keeps a backup, undoes itself "
                   "if Node would change) and tell the user in a line.")
    return out


def hackathon_line(cfg=None):
    """One line for `box status` while hackathon mode is on, else ""."""
    cfg = cfg or CFG
    if cfg.get("HACKATHON") != "1":
        return ""
    return (f"Hackathon mode until {cfg['HACKATHON_UNTIL']}: package requests open for "
            f"{cfg.get('REQUEST_OPEN_USERS') or 'the owner'} (`box help hackathon`)")


def hackathon_check(fix=False, as_json=False, repo="", quiet=False):
    """`box hackathon check`: every machine in BOXES ready for this person (lib/sbhackathon.py). Returns the rows."""
    import sbhackathon
    import sbprojects
    boxes = sb.boxes(CFG)
    me = machine_name()
    if me not in boxes:
        boxes = {me: sb.tailscale_ip4() or "", **boxes}
    dests = projects_peers()
    chosen = [n for n in sbprojects.load_choice(HOME)]
    repos = [repo] if repo else chosen
    lib = sb.LIB_DIR  # asked on the other machines too, so never this version's own folder
    box_bin = os.path.abspath(sys.argv[0])

    def envs():
        """T3's linked environments here, or None when T3 can't say (not installed, or the CLI failed)."""
        if not shutil.which("t3", path=user_env()["PATH"]):
            return None
        try:
            r = subprocess.run(["t3", "environment", "list", "--json"], env=user_env(), capture_output=True, text=True,
                               timeout=60, stdin=subprocess.DEVNULL)
            v = json.loads(r.stdout) if r.returncode == 0 else None
            return v if isinstance(v, list) else None
        except (ValueError, OSError, subprocess.TimeoutExpired):
            return None

    def run():
        res = sbhackathon.gather(boxes, me, repos, dests, lib)
        return sbhackathon.assess(res, me, boxes, repos, envs(), chosen=chosen, named_repo=repo)
    rows, done = run(), []
    if fix:
        for where, argv in sbhackathon.fixes(rows):
            label = sbhackathon.fix_label(where, argv, me)
            if where in ("here", me):
                cmd = [box_bin, *argv[1:]] if argv[0] == "box" else argv
                try:
                    r = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=1200,
                                       stdin=subprocess.DEVNULL)
                    ok, tail = r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[-1:] or [""]
                except (OSError, subprocess.TimeoutExpired) as ex:
                    ok, tail = False, [type(ex).__name__]
            else:
                try:
                    r = fed_ssh(dests[where], shlex.join(argv), timeout=1200)
                    ok, tail = r.returncode == 0, (r.stdout + r.stderr).strip().splitlines()[-1:] or [""]
                except (OSError, subprocess.TimeoutExpired, KeyError) as ex:
                    ok, tail = False, [type(ex).__name__]
            done.append({"step": label, "ok": ok, "note": tail[0][:200]})
        if done:
            rows = run()
    line = sbhackathon.summary_line(rows, repos)
    if as_json:
        print(json.dumps({"ok": all(r["ok"] for r in rows), "summary": line, "machines": rows, "repos": repos,
                          "fixed": done}))
    elif quiet:
        print(line)
    else:
        for d in done:
            print(f"fix: {d['step']}: {'done' if d['ok'] else 'failed'}" + (f" ({d['note']})" if d["note"] and not d["ok"] else ""))
        print(sbhackathon.render(rows, repos))
    return rows


def cmd_swarm(a):
    """`box swarm ARGS...`: hand over to the hackathon swarm harness when this machine has it."""
    exe = shutil.which("swarm") or next((p for p in [os.path.join(HOME, ".hk", "bin", "swarm")] if os.access(p, os.X_OK)), None)
    if not exe:
        sys.exit("The swarm harness isn't installed on this machine.")
    os.execv(exe, [exe, *a.rest])


def cmd_hackathon(a):
    if a.op == "check":
        rows = hackathon_check(a.fix, a.json, a.repo or "")
        sys.exit(0 if all(r["ok"] for r in rows) else 1)
    if a.op in (None, "status"):
        line = hackathon_line()
        print(line or "Hackathon mode is off. The owner turns it on: box hackathon on --until \"YYYY-MM-DD HH:MM\" "
                      "[--users a,b]")
        return
    if ME.pw_name not in sb.admin_users(CFG):
        sys.exit("Only the owner can turn hackathon mode on or off.")
    req = {"action": "hackathon", "op": a.op}
    if a.op == "on":
        until = a.until
        if a.hours:
            until = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + a.hours * 3600))
        if not until:
            sys.exit('give an end: --until "YYYY-MM-DD HH:MM" or --hours N')
        req.update(until=until, users=a.users or "")
    res = admin_request(req, 60)
    if not res.get("ok"):
        sys.exit(res.get("error", "that didn't work"))
    print(f"Hackathon mode on until {res['until']} (open package requests: {res['users']})" if res.get("active")
          else "Hackathon mode is off.")
    if a.op == "on" and res.get("active"):  # readiness of every machine; never fails the turn-on
        try:
            hackathon_check(quiet=True)
            print("Agents fix what they can with: box hackathon check --fix")
        except Exception as ex:  # noqa: BLE001
            print(f"(the readiness check didn't run: {str(ex)[:150]})")


def cmd_backup(a):
    """`box backup`: where this machine's backup goes and how often, and (owner) backing up to another machine or keeping
    other machines' backups here. Secrets only travel on stdin and in root-only replies (box help backup)."""
    op, arg = a.op or "status", a.arg or ""
    owner = ME.pw_name in sb.admin_users(CFG)
    if op == "status" and not owner:
        r = subprocess.run([os.path.join(sb.LIB_DIR, "sharedbox-backup"), "status"] + (["--json"] if a.json else []),
                           capture_output=True, text=True)
        print((r.stdout or r.stderr).rstrip())
        return
    if not owner:
        sys.exit("Only the owner can change where backups go.")
    if a.ids and op != "forget":
        sys.exit(f"box backup {op} takes one machine name (only forget takes several snapshot IDs)")
    if op == "status":
        req = {"action": "backup", "op": "status"}
    elif op == "auto":
        if arg not in ("on", "off"):
            sys.exit("usage: box backup auto on|off [--all]   (--all: on every linked machine too)")
        req = {"action": "backup", "op": "auto", "on": arg == "on", "all": a.all}
    elif op == "every":
        if arg not in map(str, sb.BACKUP_EVERY):
            sys.exit("usage: box backup every HOURS [--at HOUR] [--all]   (HOURS: "
                     + ", ".join(map(str, sb.BACKUP_EVERY)) + "; --at: the hour one of them starts, 0 to 23; "
                     "--all: on every linked machine too)")
        req = {"action": "backup", "op": "every", "hours": int(arg), "at": a.at, "all": a.all}
    elif op == "keep":
        if arg not in ("newest", "history"):
            sys.exit("usage: box backup keep newest|history [--all]   (newest: one backup of each machine; --all: on every linked machine too)")
        req = {"action": "backup", "op": "keep", "what": arg, "all": a.all}
    elif op == "serve" and arg == "off":
        req = {"action": "backup", "op": "serve-off"}
    elif op == "serve" and arg == "reset-records":
        req = {"action": "backup", "op": "reset-records"}
    elif op == "serve":
        if arg:
            sys.exit("usage: box backup serve [--dir FOLDER] [--port N]  |  box backup serve off|reset-records")
        req = {"action": "backup", "op": "serve", "dir": a.dir or "", "port": a.port or 0}
    elif op in ("allow", "deny"):
        if not arg:
            sys.exit(f"usage: box backup {op} MACHINE")
        req = {"action": "backup", "op": op, "name": arg}
    elif op == "forget":
        if not arg or not a.ids:
            sys.exit("usage: box backup forget MACHINE SNAPSHOT-ID... (on the machine that keeps its backups)")
        req = {"action": "backup", "op": "forget", "name": arg, "ids": a.ids}
    elif op == "key":
        # Only for `box backup to` on the other machine, over SSH: the key is a secret, so it never goes to a
        # terminal or (without the flag `box backup to` passes) to an agent's output.
        if not a.raw or sys.stdout.isatty():
            sys.exit(f"The key is a secret and is never shown. On {arg or 'that machine'}, run: "
                     f"box backup to {machine_name()}  (it fetches the key itself).")
        if not arg:
            sys.exit("usage: box backup to MACHINE (on the machine that sends its backups)")
        req = {"action": "backup", "op": "key", "name": arg}
    elif op == "to":
        if not arg:
            sys.exit("usage: box backup to MACHINE (the machine that keeps the backups)")
        key = fetch_backup_key(arg)
        req = {"action": "backup", "op": "to", "name": arg, "key": key}
    else:
        sys.exit("usage: box backup [status|auto on|off [--all]|every HOURS [--at HOUR] [--all]|serve [off]|allow MACHINE|deny MACHINE|forget MACHINE ID...|"
                 "to MACHINE]")
    res = admin_request(req, 600 if op in ("auto", "every", "keep", "serve", "to", "allow", "forget") else 180, wipe=op == "key")
    if not res.get("ok"):
        sys.exit(res.get("error", "that didn't work"))
    if op == "key":
        print(res["key"])   # a secret: piped straight into `box backup to` on the other machine
        return
    if a.json:
        print(json.dumps(res))
        return
    if op == "status":
        print(backup_status_text(res))
        return
    print(res.get("message", "done"))


def fetch_backup_key(keeper):
    """The key KEEPER holds for this machine, fetched over SSH and kept in memory: never printed or written."""
    if not sb.BOX_NAME_RE.fullmatch(keeper):
        sys.exit(f"{keeper!r} isn't a machine name")
    try:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", keeper, "box", "backup", "key",
                            machine_name(), "--raw"], capture_output=True, text=True, timeout=180,
                           stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        sys.exit(f"{keeper} didn't answer over SSH within 3 minutes.")
    except OSError as e:
        sys.exit(f"couldn't start ssh: {e}")
    key = (r.stdout or "").strip()
    if r.returncode or not key:
        sys.exit(f"{keeper} didn't give this machine a backup key: "
                 + ((r.stderr or "").strip()[-300:] or f"ssh exited with {r.returncode}")
                 + f" (on {keeper}: box backup allow {machine_name()})")
    if len(key) > 3500:
        sys.exit(f"{keeper} sent something too long to be a backup key.")
    return key


def backup_status_text(d):
    def when(ts):
        return fmt_ts(ts) if ts else "never"
    out = []
    if not d.get("on"):
        out += [str(d.get("line") or "Backups: off") + ".", *(d.get("notes") or [])]
    else:
        to = d.get("where") or d.get("repo")
        line = f"Backups: {d.get('often') or 'every hour'} to {to}; last one {when(d.get('last_ok'))}"
        if d.get("remote_last"):
            line += f", newest snapshot there {when(d['remote_last'])}"
        elif d.get("remote_error"):
            line += f" (couldn't ask {to} for its newest snapshot: {d['remote_error']})"
        if d.get("error"):
            line += f". Failing: {d['error']}"
        out.append(line + ".")
        if d.get("kind") == "rest":
            out.append(f"Old snapshots are thinned out by {to}; this machine can only add new ones.")
        t = d.get("test") or {}
        if t.get("good"):
            out.append(f"Last test restore that worked: {when(t['good'])}.")
        out += d.get("notes") or []
    sv = d.get("serving") or {}
    if sv.get("dir"):
        out.append(f"Keeping other machines' backups in {sv['dir']} at {sv.get('listen') or '?'} "
                   f"({'running' if sv.get('active') else 'not running'}).")
        if sv.get("records_problem"):
            out.append(f"  Nothing is noted or thinned out: {sv['records_problem']}.")
        for m in sv.get("machines") or []:
            state = "" if m.get("allowed") else " (not allowed any more; kept)"
            p = m.get("prune") or {}
            note = p.get("error") or p.get("warning") or m.get("unreadable")
            counts = ", ".join(x for x in (f"{p['odd']} dated wrongly" if p.get("odd") else "",
                                           f"{p['untagged']} without the hourly tag" if p.get("untagged") else "")
                               if x)
            out.append(f"  {m.get('name')}: newest snapshot {when(m.get('last'))}{state}"
                       + (f" ({counts}; kept, never thinned out)" if counts else "")
                       + (f". {note[:1].upper()}{note[1:]}" if note else ""))
            if p.get("odd_ids"):
                ids = [i[:8] for i in p["odd_ids"]]
                out.append(f"    dated wrongly: {' '.join(ids[:20])}" + (f" (+{len(ids) - 20} more)" if len(ids) > 20
                                                                          else ""))
    return "\n".join(out)


def cmd_reboot(a):
    op = a.op or "status"
    if op == "status":
        rb = sb.reboot_info(CFG)
        data = {"hold_until": CFG.get("REBOOT_HOLD_UNTIL", "").strip() if rb.get("hold_until") else "",
                "next_reboot": fmt_ts(rb["at"]) if rb.get("at") else "",
                "why": rb.get("why") or "", "schedule": rb.get("schedule") or ""}
        if a.json:
            print(json.dumps(data))
            return
        if data["hold_until"]:
            print(f"Automatic reboots paused until {data['hold_until']}.")
        if data["next_reboot"]:
            print(f"Next reboot: {data['next_reboot']} ({data['why']}).")
        else:
            print("No reboot scheduled.")
        return
    if ME.pw_name not in sb.admin_users(CFG):
        sys.exit("Only the owner can pause or resume automatic restarts.")
    if op in ("off", "resume"):
        req = {"action": "reboot-hold", "op": "off"}
    else:
        until = a.until
        if a.hours is not None:
            if a.hours <= 0:
                sys.exit("--hours must be greater than 0")
            until = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + a.hours * 3600))
        if not until:
            until = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 24 * 3600))
        req = {"action": "reboot-hold", "op": "on", "until": until}
    res = admin_request(req, 60)
    if not res.get("ok"):
        sys.exit(res.get("error", "that didn't work"))
    if a.json:
        print(json.dumps(res))
        return
    if res.get("active"):
        extra = " Cancelled a pending scheduled reboot." if res.get("cancelled") else ""
        nxt = f" Next scheduled reboot: {fmt_ts(res['next_reboot'])}." if res.get("next_reboot") else ""
        print(f"Automatic reboots paused until {res['until']}.{extra}{nxt}")
    else:
        nxt = f" Next scheduled reboot: {fmt_ts(res['next_reboot'])}." if res.get("next_reboot") else ""
        print(f"Automatic reboots resumed.{nxt}")


def cmd_status(a):
    if (CFG.get("PUBLIC_MODE") or "").strip().lower() == "funnel":
        print("The public website is off on this machine (its old setup isn't supported any more). Ask the owner to "
              "turn the public site back on; T3 and the dashboard still work over Tailscale.", file=sys.stderr)
    if a.agent:
        try:
            auto_issues()
        except Exception:  # never break session start
            pass
        try:
            import sbroute
            sbroute.session_path(CFG, HOME)
        except Exception:  # never break session start
            pass
    g = gather(0.1 if a.agent else 0.5)
    if a.json:
        g["advice"] = advice(g)
        import sbmsg
        g["inbox"] = dict(zip(("open", "unread"), sbmsg.unread_count(ME.pw_name, HOME)))
        print(json.dumps(g, indent=2))
        return
    b, live, lim, j = g["box"], g["live"] or {}, g["limits"], g["janitor"]
    lines = []
    if a.agent:
        lines.append(f"## Machine status for {g['user']} ({time.strftime('%H:%M')})")
    word = {"calm": "Normal", "moderate": "Busy", "busy": "Overloaded"}.get(b["level"], b["level"])
    disk = (f"{size_text(b['disk_free'])} free of {size_text(b['disk_total'])}" if b.get("disk_total")
            else "unknown")
    lines.append(f"Machine: {word} (load {b['loadavg'][0]:.1f} of {b['ncpu']} cores) · "
                 f"Memory: {size_text(b['mem_avail'])} free of {size_text(b['mem_total'])} · Disk: {disk}")
    if hackathon_line():
        lines.append(hackathon_line())
    if lim:
        mem_cap = size_text(lim["MEMORY_MAX"])
        mem_lim = (f"{size_text(lim['MEMORY_LOW'])} guaranteed, up to {mem_cap}" if lim.get("MEMORY_LOW") else mem_cap)
        lines.append(f"You: CPU {live.get('cpu_pct', 0)}% | "
                     f"RAM {size_text(live.get('mem_used') if live.get('mem_used') is not None else live.get('mem', 0))} ({mem_lim}) | "
                     f"processes {live.get('pids', 0)} of {lim['TASKS_MAX']} | "
                     + (f"disk {sb.disk_usage_text(j)} of {lim['DISK_BUDGET_GB']} GB" if j.get("disk") is not None else
                        f"disk use unknown (you can use {lim['DISK_BUDGET_GB']} GB)")
                     + (f" (measured {fmt_ts(j['measured'])})"
                        if j.get("measured") and j.get("disk") is not None and not j.get("disk_stale") else ""))
        if g["ports"]:
            lines.append(f"Ports: {g['ports'][0]}-{g['ports'][1]}  |  servers: "
                         + (", ".join(f"{s['name']}({s['state']})" for s in j.get("services", [])) or "none"))
    for ad in advice(g):
        lines.append(("- " if a.agent else "! ") + ad)
    import sbmsg
    n_open, n_unread = sbmsg.unread_count(ME.pw_name, HOME)
    if n_unread:
        lines.append(f"Inbox: {n_unread} unread of {n_open} open message(s)"
                     + (" (mention it; `box msg inbox` when your user asks)" if a.agent else " (box msg inbox)"))
    from sbboxproblems import status_line
    if status_line():
        lines.append(status_line())
    import sbpause
    if waits := sbpause.status_line(HOME):
        lines.append(waits)
    if a.agent and g["friend"]:
        lines.append("Rules: projects are git repos in ~ (archived after "
                     f"{CFG['PROJECT_TTL_DAYS']} idle days, only if fully pushed), ~/keep is never touched; servers via "
                     "`box serve`; what runs for you: `box running`; log anything about this machine that slows you down or "
                     "fails with `box issue \"...\"`. Full rules: `box rules`.")
    print("\n".join(lines))
