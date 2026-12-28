"""T3 never comes up empty where it had threads.

T3 makes a new, empty history when it finds none. After a move that stopped halfway, a drive that isn't mounted or a lost
folder, that empty T3 answers like a healthy one: every check says "running", people see no threads and are asked to sign in
again, and the next backup replaces the good copy with the empty one. So each account notes how many threads its T3 had
(SEEN, outside T3's own folder), and:
  - T3 doesn't start while its history is gone (`box _t3-guard`, before sb-t3 starts); nothing is written, so the real
    history can come back to its place, and the next visit starts T3 as before;
  - the T3 pass every ten minutes says so (`lost` in t3.json), which the hourly check turns into an alert;
  - a backup never replaces a copy that has threads with one that has none (sbbackupauto.copy_db).
Stdlib only: the backup runs it as each account with `python3 -I`."""

import json
import os
import sqlite3
import time
import urllib.parse

DB = os.path.join(".t3", "userdata", "statev2.sqlite")
MIN_THREADS = 5     # fewer than this may have been deleted by hand


def threads(db):
    """How many threads a T3 history has, deleted ones too. 0: there is no history. None: it can't be told, which never counts as lost."""
    try:
        if not os.path.getsize(db):
            return 0
    except FileNotFoundError:
        return 0
    except OSError:
        return None
    try:
        con = sqlite3.connect(f"file:{urllib.parse.quote(db)}?mode=ro", uri=True, timeout=10)
        try:
            return con.execute("SELECT count(*) FROM orchestration_v2_projection_threads").fetchone()[0]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def seen_path(home):
    return os.path.join(home, ".sharedbox", "t3-seen.json")


def load(home):
    try:
        with open(seen_path(home)) as f:
            d = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in d.items() if isinstance(v, dict) and isinstance(v.get("threads"), int)} if isinstance(d, dict) else {}


def save(home, seen):
    path = seen_path(home)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(seen, f)
    os.chmod(path + ".tmp", 0o600)
    os.replace(path + ".tmp", path)


def check(home, t3_home=None, now=None):
    """"" when the T3 in t3_home (default: this account's) has its threads, else what is wrong. Notes the count when it's fine."""
    db = os.path.join(t3_home or home, DB)
    seen, n = load(home), threads(db)
    had = seen.get(db, {}).get("threads", 0)
    if n is None:
        return ""
    if n == 0 and had >= MIN_THREADS:
        day = time.strftime("%Y-%m-%d %H:%M", time.localtime(seen[db].get("ts") or 0))
        return f"it had {had} threads on {day}, and {os.path.dirname(db)} has none now"
    if n and (n != had or (now or time.time()) - (seen[db].get("ts") or 0) > 86400):
        seen[db] = {"threads": n, "ts": int(now or time.time())}
        save(home, seen)
    return ""


def forget(home):
    """The person wants to begin again with an empty T3 (`box t3 start --empty`)."""
    seen = load(home)
    if seen.pop(os.path.join(home, DB), None):
        save(home, seen)
