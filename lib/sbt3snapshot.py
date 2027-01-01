"""Read-only check of the saved T3 history for the public site, run as the account that owns it.

Only on explicit request. A local SQLite copy can be intact without having reached another machine.
This never grants the main role or opens T3's live database.
"""

import contextlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
import urllib.parse

OWNER_CHECK_SECONDS = 900

HAS_CONVERSATION = """
SELECT 1 FROM orchestration_v2_projection_threads AS t
JOIN projection_projects AS p ON p.project_id = t.project_id
JOIN orchestration_v2_projection_messages AS m ON m.thread_id = t.thread_id
WHERE t.deleted_at IS NULL AND p.deleted_at IS NULL AND m.role IN ('user', 'assistant')
LIMIT 1
"""

REASONS = {
    "busy": "A transfer or restore is using the standby history. Try again after it finishes.",
    "switched": "The main machine, role or selected history changed during the check. Run the test again.",
    "missing": "There is no saved T3 history on this machine.",
    "stale": "The saved T3 history is more than two backup intervals old.",
    "future": "The saved T3 history has a time in the future. Check this machine's clock.",
    "empty": "The saved T3 history has no conversations with messages.",
    "incomplete": "The saved T3 history still has separate database changes.",
    "changed": "The saved T3 history changed during the check. Try again.",
    "unreadable": "The saved T3 history could not be read or did not pass its database check.",
    "timeout": "The saved T3 history took too long to check.",
    "no-owner": "There is no owner account to check for a saved T3 history.",
}


def inspect_copy(path, now, max_age, *, defer_integrity=False):
    """Inspect a single self-contained snapshot, never sqlite sidecars, raw messages or account data."""
    def stamp():
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or os.path.realpath(path) != path:
            raise OSError("unexpected file")
        return st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns

    def sidecars():
        return any(os.path.lexists(path + suffix) for suffix in ("-wal", "-journal", "-shm"))

    try:
        before = stamp()
        if not before[2]:
            return {"state": "empty"}
        age = now - before[-1] / 1e9
        if age < -300:
            return {"state": "future"}
        if age > max_age:
            return {"state": "stale", "age_s": int(age)}
        if sidecars():
            return {"state": "incomplete"}
        uri = "file:" + urllib.parse.quote(path) + "?mode=ro&immutable=1"
        with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            # Only a sender with an explicit promise of full verification on
            # receipt can defer this scan. Every saved copy is checked locally.
            if not defer_integrity and db.execute("PRAGMA quick_check(1)").fetchone() != ("ok",):
                return {"state": "unreadable"}
            # A database can be valid SQLite and still be an empty replacement or have only deleted threads.
            row = db.execute(HAS_CONVERSATION).fetchone()
        if before != stamp() or sidecars():
            return {"state": "changed"}
        return {"state": "ok" if row else "empty", "age_s": max(0, int(age))}
    except FileNotFoundError:
        return {"state": "missing"}
    except (OSError, sqlite3.Error):
        return {"state": "unreadable"}


def owner_copy(cfg, *, timeout=40):
    """Use the same slot as sbbackupauto.copy_t3, including the separate home of a moved site."""
    import sbbackupauto as auto
    import sbcommon as sb
    owner = sb.owner_account(cfg)
    if not owner:
        return {"state": "no-owner"}
    slot = auto.site_copy(cfg, owner)
    path = os.path.join(auto.T3_COPIES, slot[0] if slot else owner.pw_name, os.path.basename(auto.T3_DB))
    # The database and its folder are writable by the account. Never parse them with root privileges.
    cmd = [sys.executable, "-I", os.path.abspath(__file__), path, str(2 * sb.backup_every(cfg) * 3600)]
    if os.geteuid() != owner.pw_uid:
        cmd = ["setpriv", "--reuid", str(owner.pw_uid), "--regid", str(owner.pw_gid),
               "--clear-groups", "--no-new-privs", "--", *cmd]
    try:
        result = subprocess.run(cmd, cwd="/", capture_output=True, text=True, timeout=timeout)
        if not result.returncode:
            data = json.loads(result.stdout)
            if isinstance(data, dict) and data.get("state") in (*REASONS, "ok"):
                return data
    except subprocess.TimeoutExpired:
        return {"state": "timeout"}
    except (OSError, ValueError):
        pass
    return {"state": "unreadable"}


def test_target(st):
    """Identify the history to check, independently of unrelated changes in the latest roster."""
    me = st["me"]
    copy = (st.get("standby_histories") or {}).get(me) if me in st["order"] else None
    return {"me": me, "main": st.get("main"), "mode": st.get("mode"), "epoch": st.get("epoch"),
            "copies": st.get("copies"), "capture": copy.get("saved") if copy else None}


def finish_test(result, check, *, standby):
    """Combine file verification with the current machine checks. Never accept an unchecked result."""
    st, issues = result["status"], result["issues"]
    result.pop("history_pending", None)
    passed = check.get("state") == "ok"
    if standby:
        st["local_standby_verified"] = passed
        st["standby_check"] = check
    else:
        st["t3_snapshot"] = check
    if not passed:
        issues.append(REASONS.get(check.get("state"), "The local standby history failed its file check."))
    message = "All Successor checks passed." if not issues else f"Found {len(issues)} issue(s) to fix."
    if passed:
        message += " The local standby history passed its check." if standby else " The local T3 history passed its check."
    reports = st.get("standby_histories") or {}
    usable = [name for name in st["order"] if name in reports]
    if usable:
        message += " A recent verified transfer was reported by " + ", ".join(usable) + "."
    result.update(ready=not issues, message=message)
    return result


if __name__ == "__main__":
    print(json.dumps(inspect_copy(sys.argv[1], time.time(), int(sys.argv[2]))))
