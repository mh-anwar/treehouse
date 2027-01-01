"""The machine's activity log as sentences (lib/sharedbox-web): the owner Activity tab and each person's own activity."""

import html
import re
import time

import sbcommon as sb
from sbwebhtml import ago_text

SAFE_EVENTS = ("user_created", "tools_updated", "skill_shared")


def box_feed(n=6, me=None):
    """Recent box-wide happenings, worded for friends. Never shows emails or logins. Skips `me`'s own events
    (they're under "Your activity" already)."""
    out = []
    for ev in reversed(sb.recent_events(80)):
        k, user = ev.get("kind"), str(ev.get("user") or "")
        if k not in SAFE_EVENTS or (me and user == me):
            continue
        if k == "user_created":
            txt = f"<b>{html.escape(user)}</b> joined this machine"
        elif k == "tools_updated":
            txt = "Coding agents were updated to their newest versions"
        elif k == "skill_shared":
            txt = (f"<b>{html.escape(user)}</b> shared the skill <code>{html.escape(str(ev.get('skill', '')))}</code>"
                   " (<code>box skills</code>)")
        else:
            continue
        out.append(f"<li><span class='mut'>{html.escape(ago_text(ev.get('ts', 0)))}</span> · {txt}</li>")
        if len(out) >= n:
            break
    return out


EVENT_TEXT = {
    "backup_limit_grown": "the machine made more room for backups",
    "idle_moved": "treehouse moved or cleared idle temporary files for {user}",
    "problem_mail_failed": "treehouse could not email a problem alert",
    "reboot_cancel_failed": "treehouse could not cancel the planned restart",
    "reboot_cancelled": "treehouse cancelled the restart while work was in progress",
    # kind -> sentence; {user} is the actor (bold), other {fields} come from the event
    "user_created": "{user} joined this machine",
    "t3_relink": "{user} tried {account}'s T3 links again: {result}",
    "user_removed": "{user}'s account was removed",
    "user_suspended": "{user} was suspended",
    "user_resumed": "{user} was resumed",
    "user_killed": "{user}'s processes were stopped",
    "invite_created": "{user} invited {email}",
    "invite_used": "{user} used an invite",
    "cf_access": "{email} can now sign in as {user}",
    "owner_paired": "{user} opened T3 in a new browser",
    "tools_updated": "coding agents were updated",
    "account_tools_updated": "{user}'s {what} were updated to their newest versions",
    "boxes_set": "{user} set the list of machines: {boxes}",
    "tools_added": "installed {packages}",
    "tools_removed": "removed {packages}",
    "skill_shared": "{user} shared the agent skill {skill}",
    "skill_unshared": "{user} removed the skill {skill}",
    "shared_created": "{user} created the group server {server}",
    "shared_described": "{user} described the group server {server}",
    "oom_kill": "the machine ran out of memory and stopped {user}'s {what}",
    "shared_set": "{user} set the group server {server} to run `{cmd}`",
    "shared_start": "{user} started the group server {server}",
    "shared_stop": "{user} stopped the group server {server}",
    "shared_restart": "{user} restarted the group server {server}",
    "shared_removed": "{user} removed the group server {server} (code kept in the trash)",
    "limits_changed": "{user}'s limits were changed",
    "memory_boost": "{user} boosted their memory limit",
    "boost": "{user} boosted their memory limit",
    "hackathon_set": "{user} changed hackathon mode",
    "hackathon_on": "hackathon mode started",
    "hackathon_off": "hackathon mode ended",
    "reboot_hold_set": "{user} paused or resumed automatic restarts",
    "reboot_hold_on": "automatic restarts paused",
    "reboot_hold_off": "automatic restarts resumed",
    "over_budget": "{user} went over their disk limit",
    "deleted": "the automatic cleanup removed {user}'s {path}",
    "disk_pressure": "the disk is getting full",
    "disk_reserve_freed": "the disk was nearly full, so the space kept back for that was let go",
    "janitor_error": "the cleanup job hit an error",
    "cloudflare_setup": "the public site was set up ({host})",
    "cloudflare_ssh": "SSH through Cloudflare was turned on",
    "admin_drop_refused": "someone who isn't the owner tried to use an owner-only command",
    "shared_drop_refused": "a non-member tried to control a group server",
    "team_link": "{user} let {to}'s agents work in their T3",
    "team_unlink": "{user} stopped {to}'s agents working in their T3",
    "telegram_linked": "{user} connected Telegram",
    "telegram_off": "{user} turned Telegram off",
    "running_stopped": "{by} stopped something of {user}'s from the All running tab",
    "hackathon_paused": "hackathon mode paused {user}'s server {server}",
    "hackathon_resumed": "{user}'s server {server} started again after hackathon mode",
    "hackathon_resume_failed": "{user}'s server {server} didn't start again after hackathon mode (tried for a day)",
    "archived": "{user}'s idle project {project} was archived (box restore brings it back)",
    "archive_warned": "{user} was told some idle projects will be archived soon: {projects}",
    "backup_auto_off": "{user} turned automatic backups off",
    "backup_auto_on": "{user} turned automatic backups on",
    "backup_auto_set": "automatic backups found a place: {to}",
    "backup_every": "{user} set backups to {often}",
    "backup_keep": "{user} chose which backups are kept: {what}",
    "backup_failed": "a backup failed",
    "backup_odd_snapshots": "{count} backups from {machine} are dated far from when they arrived",
    "backup_password_kept": "this machine now keeps a copy of {machine}'s backup password",
    "backup_password_shown": "{user} looked at the backup password",
    "backup_prune_failed": "thinning out the backups kept here failed",
    "backup_records_reset": "{user} started the records of arriving backups again",
    "backup_records_started": "the records of arriving backups started",
    "backup_records_unusable": "the records of arriving backups can't be used",
    "backup_serve_allow": "{machine} may now send its backups here",
    "backup_serve_deny": "{machine} can no longer send backups here",
    "backup_serve_forget": "{user} removed {count} backups of {machine}",
    "backup_serve_off": "{user} stopped keeping other machines' backups here",
    "backup_serve_on": "{user} set this machine to keep other machines' backups",
    "backup_target_set": "backups now go to {to}",
    "backup_test_failed": "the weekly test restore of the backups failed",
    "boost_ended": "{user}'s memory boost ended",
    "caches_pruned": "{user}'s caches were cleared",
    "db_idle_stopped": "{user}'s unused database stack {stack} was stopped (data kept; docker start brings it back)",
    "janitor_leftover_stopped": "the cleanup stopped what a finished agent session of {user}'s left running",
    "janitor_container_stopped": "the cleanup stopped a test container of {user}'s whose command had ended",
    "janitor_zombies_nudged": "the cleanup reminded a program of {user}'s to collect its finished processes",
    "janitor_mode": "{user} set the cleanup to {mode}",
    "problem_agent": "{user} turned handing problems to an agent {mode}",
    "problem_stewards": "{user} turned agent threads for wasteful services {mode}",
    "problem_asked": "an agent asked {user} for a decision about a problem",
    "emergency_standby": "{user} chose which machine writes to the owner when the main one is dead: {machine}",
    "drop_junk_removed": "an unexpected file in a request folder was removed",
    "fed_packages": "installed {packages} to match the other machines",
    "successor_setup": "{user} registered the machines with the outside referee: {machines}",
    "fed_settings": "settings now match {box}: {settings}",
    "fed_trust": "this machine now trusts {box}",
    "invite_revoked": "{user} cancelled an invite",
    "main_handed_over": "the main role moved to {to}",
    "main_handover_abandoned": "{user} gave up the hand-over to {to}",
    "main_handover_abandoned_but_taken": "{to} took the main role after the hand-over was given up",
    "main_handover_abandoned_forgotten": "{user} stopped asking {to} about a given-up hand-over",
    "main_handover_changed_since": "accounts changed here during the hand-over to {to}: {names}",
    "main_handover_unconfirmed": "the hand-over to {to} isn't confirmed yet",
    "main_take_failed": "taking over the main role failed; this machine stays a secondary",
    "main_taken": "this machine is the main machine now",
    "successor_mode": "{user} set the Successor rule to {mode}",
    "standby_copies_enabled": "{user} enabled scheduled T3 history copies on {machine}",
    "standby_copies_disabled": "{user} stopped scheduled T3 history copies on this machine",
    "successor_forced_takeover": "{user} manually moved the main role here (epoch {epoch})",
    "net_guard": "the network check acted: {action}",
    "power_off": "{user} turned {box} off",
    "machine_code": "{user} made a code for a new machine, {machine}",
    "machine_code_cancelled": "{user} cancelled the code for {machine}",
    "machine_code_twice": "Two computers used the code for {machine}: {first} joined, {second} was refused",
    "machine_joined": "{machine} joined the machines, from {address}",
    "machine_removed": "{user} removed {machine} from the machines",
    "machine_unlinked": "{main} removed this machine from the linked ones",
    "machine_list": "The list of machines from {main} changed: {changes}",
    "machine_follow": "{user} made {main} the machine this one takes its list of machines from",
    "machine_owner_ssh": "{user} changed whether the owner account can sign in from {machine} on the others",
    "machine_join_started": "This machine asks {main} to let it join",
    "machine_join_done": "This machine joined {main}",
    "power_on": "{user} turned {box} on",
    "request_agent": "the request agent looked at {user}'s request",
    "request_agent_failed": "the request agent couldn't decide on {user}'s request; it went to the owner",
    "request_agent_ran": "the request agent did what {user} asked",
    "request_approved": "{user}'s request was approved",
    "request_filed": "{user} sent a request: {what}",
    "request_done": "{user}'s request is done: {what}",
    "request_declined": "{user}'s request was declined: {what}",
    "request_failed": "{user}'s request failed: {what}",
    "request_units_off": "installed {packages} with their system services off",
    "scratch_cleared": "{user}'s old scratch files were cleared",
    "self_heal": "the machine restarted {unit} after it failed",
    "skills_hook": "the skills repo {repo} was pulled after a push",
    "team_removed": "{user} removed the team {team}",
    "team_create": "{user} started the team {team}",
    "team_join": "{user} joined the team {team}",
    "telegram_setup": "{user} set up the Telegram bot",
    "telegram_unlinked": "{user} disconnected Telegram",
    "telegram_pin_set": "{user} chose a PIN for their agent in Telegram",
    "telegram_pin_reset": "{user} removed the PIN for their agent in Telegram",
    "telegram_pin_blocked": "{user}'s agent was locked in Telegram after too many wrong PINs",
    "telegram_phone_code": "{user} got a code for the T3 app on their phone from the Telegram bot",
    "team_repo_problem": "{user}'s team {team} has a repository problem: {why}",
    "team_repo_replaced": "the team {team}'s repository wasn't safe to keep using, so it was set aside and an empty one put in its place ({why})",
    "treehouse_update_warning": "a treehouse update couldn't get the newest version first and used the copy already on this machine: {warning}",
    "maintenance": "{user} turned planned maintenance {op} for {machine} (no down alerts or waiting for it)",
    "treehouse_updated": "treehouse was updated to {commit}",
    "treehouse_update_failed": "a treehouse update failed (the update panel in Settings says why)",
    "update_step": "a step the last update needs is now {state}: {step}",
    "treehouse_update_rolled_back": "a treehouse update failed its checks; the version before was put back",
    "update_start_failed": "the new version {commit} didn't start, so the machine went back to the one before by itself",
    "treehouse_update_started": "{user} started a treehouse update",
    "tune_service": "{user} changed the machine service {unit} ({op})",
    "user_mirrored": "{user}'s account was copied here from {home}",
    "vuln_scan": "the security scan ran",
    "vuln_scan_failed": "the security scan failed",
    "weekly_clean": "the weekly cleanup ran for {user}",
    "reboot_postponed": "the scheduled restart waited for agents to finish",
    "reboot_scheduled": "the machine restarted ({why})",
    "reboot_skipped": "a restart was left for another night: {why}",
    "restart_go": "the machine restarted ({why}) after checking its startup and telling the other machines",
    "restart_refused": "the machine didn't restart: {reason}",
    "boot_ok": "the machine started ({stage}, Linux {kernel})",
    "recovery_alert": "the owner was told: {title}",
    "recovery_repair": "remote recovery repaired the {what}",
    "recovery_pin": "the newest kernel failed to start twice, so Linux {kernel} is used for now",
    "recovery_unpin": "a newer kernel is tried again",
    "recovery_login": "{by} logged in over recovery SSH",
    "recovery_firewall": "the recovery SSH firewall rules were updated",
    "recovery_setup_failed": "remote recovery couldn't set up its {what}",
    "peer_offline": "{peer} went offline",
    "peer_back": "{peer} is back online",
    "recovery_gate_error": "the check before a restart or an update hit an error of its own: a restart goes ahead, an update waits for another night",
    "update_held": "the treehouse update waited: {because}",
}
# logged for the record (or shown elsewhere), never as a line in the activity lists: messages are private
EVENT_INTERNAL = {"msg"}


def event_text(ev):
    """One events.jsonl line as a plain sentence (owner account's log, and each friend's own activity)."""
    e = html.escape
    kind = str(ev.get("kind") or "?")
    if kind == "balance":
        return ("The machine got busy for a while" if ev.get("cpu_busy") or ev.get("mem_tight")
                else "The machine is quiet again")
    tpl = EVENT_TEXT.get(kind)
    fields = {k: (" ".join(map(str, v)) if isinstance(v, list) else str(v)) for k, v in ev.items()
              if k not in ("ts", "kind") and v not in (None, "", [], {})}
    actor = str(ev.get("user") or "")
    fields["user"] = actor if actor and actor not in ("box", "root", "sharedbox") else (
        "the owner" if kind.startswith(("invite", "user_", "limits", "hackathon_set", "reboot_hold_set", "boxes"))
        else "the machine")
    if tpl:
        def sub(m):
            k = m.group(1)
            v = sb.printable(fields.get(k, "?"))[:120]
            return f"<b>{e(v)}</b>" if k == "user" else f"<code>{e(v)}</code>" if k in ("cmd", "file", "path") \
                else e(v)
        tpl_txt = tpl.replace("`", "")
        txt = re.sub(r"\{(\w+)\}", sub, e(tpl_txt))
        if not tpl_txt.startswith("{"):
            return txt[:1].upper() + txt[1:]
        return "<b>" + txt[3:4].upper() + txt[4:] if txt.startswith("<b>the ") else txt
    bits = [f"{e(k)} {e(sb.printable(v)[:80])}" for k, v in fields.items() if k != "user"]
    return f"<b>{e(fields['user'])}</b> · {e(kind.replace('_', ' '))}" + (" · " + ", ".join(bits) if bits else "")


def own_events(name, n=8):
    """This person's own activity (their account, their servers, their sign-ins), newest first."""
    out, last_sig = [], None
    for ev in reversed(sb.recent_events(300)):
        # only kinds with a plain sentence: anything else is box-internal detail
        if isinstance(ev, dict) and ev.get("user") == name and ev.get("kind") in EVENT_TEXT \
                and ev.get("kind") not in ("admin_drop_refused", "shared_drop_refused", "janitor_error"):
            sig = {k: v for k, v in ev.items() if k != "ts"}
            if out and sig == last_sig:
                continue
            last_sig = sig
            out.append(f"<li><span class='mut'>{html.escape(ago_text(ev.get('ts', 0)))}</span> · "
                       f"{event_text(ev)}</li>")
            if len(out) >= n:
                break
    return out


# where each kind of event's thing lives on the dashboard, and which ones need the owner to look
EVENT_PLACE = {"user_created": "people#friends", "user_removed": "people#friends", "user_suspended": "people#friends",
               "user_resumed": "people#friends", "invite_created": "people#invite", "invite_used": "people#friends",
               "invite_revoked": "people#invite", "cf_access": "people#friends", "tools_updated": "settings#update",
               "tools_added": "settings#update", "tools_removed": "settings#update",
               "shared_created": "servers#shared", "shared_described": "servers#shared", "shared_set": "servers#shared",
               "shared_start": "servers#shared", "shared_stop": "servers#shared", "shared_restart": "servers#shared",
               "shared_removed": "servers#shared", "oom_kill": "running", "running_stopped": "running",
               "over_budget": "people#friends", "deleted": "people#friends", "disk_pressure": "machines", "disk_reserve_freed": "machines",
               "hackathon_set": "settings#hackathon", "hackathon_on": "settings#hackathon",
               "hackathon_off": "settings#hackathon", "hackathon_paused": "running", "hackathon_resumed": "running",
               "hackathon_resume_failed": "running",
               "telegram_linked": "settings#telegram-setup", "telegram_off": "settings#telegram-setup",
               "balance": "machines", "janitor_error": "machines", "boxes_set": "machines"}
EVENT_TAB = {"people": "Friends", "settings": "Settings", "servers": "Servers", "running": "All running",
             "machines": "Machines"}   # the tabs those are on, as the tab bar names them
EVENT_ATTENTION = {"oom_kill", "over_budget", "disk_pressure", "disk_reserve_freed", "janitor_error", "admin_drop_refused",
                   "shared_drop_refused", "backup_failed", "backup_test_failed", "backup_prune_failed",
                   "backup_records_unusable", "backup_odd_snapshots", "treehouse_update_failed", "treehouse_update_rolled_back", "update_start_failed",
                   "problem_mail_failed", "reboot_cancel_failed", "main_take_failed", "main_handover_unconfirmed", "vuln_scan_failed", "request_agent_failed",
                   "restart_refused", "recovery_setup_failed", "recovery_pin",
                   "recovery_gate_error"}


def events_section(n_events=40):
    e = html.escape
    # -- every event, newest first; runs of the same kind+user fold into one line
    evs, folded = list(reversed(sb.recent_events(200))), []
    for ev in evs:
        if not isinstance(ev, dict) or ev.get("kind") in EVENT_INTERNAL:
            continue
        key = (ev.get("kind"), ev.get("user"))
        if folded and folded[-1][0] == key and ev.get("kind") in ("balance", "janitor_error"):
            folded[-1][2] += 1
            continue
        folded.append([key, ev, 1])
        if len(folded) >= n_events:
            break
    out = []
    out.append("<section class='sec'><ul class='ev'>" + ("".join(
        f"<li><span class='mut'>{e(ago_text(ev.get('ts', 0)))}</span> · "
        f"{event_text(ev).replace('<b>The owner</b>', '<b>You</b>').replace('<b>the owner</b>', '<b>you</b>')}"
        + (f" <span class='pill'>×{cnt}</span>" if cnt > 1 else "")
        + (" <span class='pill warn attn'>Needs attention</span>" if ev.get("kind") in EVENT_ATTENTION
           and time.time() - float(ev.get("ts") or 0) < 2 * 86400 else "")
        + (f" · <a href='/_box/me?tab={EVENT_PLACE[ev.get('kind')]}'>Open {EVENT_TAB[EVENT_PLACE[ev.get('kind')].split('#')[0]]}</a>"
           if ev.get("kind") in EVENT_PLACE else "") + "</li>" for _, ev, cnt in folded)
        or "<li class='mut'>Nothing yet</li>") + "</ul></section>")
    return "".join(out)
