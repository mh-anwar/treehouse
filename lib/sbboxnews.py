"""`box news`: what the installed version changed, and what an update still needs from somebody (lib/sbnews.py)."""

import json
import os
import sys

import sbcommon as sb
import sbnews
from sbboxask import admin_request
from sbboxcore import CFG
from sbboxt3 import is_t3_owner


def update_record():
    d = sb.read_json(os.path.join(sb.STATE_DIR, "update.json"), {}) or {}
    return d if isinstance(d, dict) else {}


def news():
    upd = update_record()
    version = sbnews.installed(upd)
    return {"ok": True, "version": version,
            "changes": [{"version": v, "sections": [{"title": h, "items": i} for h, i in parts]}
                        for v, parts in sbnews.changes(version, sbnews.shown(upd.get("previous")))],
            "steps": [{"name": n, "title": d["title"], "by": d["by"], "key": sbnews.key_of(n)[:6]}
                      for n, d in sbnews.open_steps()]}


def cmd_news(a):
    states = sbnews.state()
    if a.check:
        if not is_t3_owner():
            sys.exit("Only the owner account's agents can have the machine looked at again. It happens every hour by itself.")
        got = admin_request({"action": "problems", "op": "steps"}, 120)
        if not got.get("ok"):
            sys.exit(got.get("error") or "That didn't work. The machine looks again within the hour.")
        states = got["steps"]
    if a.step:
        name = sbnews.find(a.step)
        if not name:
            sys.exit(f"The version installed here has no step called {sb.printable(a.step)[:40]}. `box news` lists what is open.")
        d = sbnews.steps()[name]
        if a.json:
            print(json.dumps({"ok": True, "name": name, "state": states.get(name) or {}, **d}))
        else:
            print(sbnews.render(name, d, states.get(name)))
        return
    n = news()
    if a.json:
        print(json.dumps(n))
        return
    print(f"This machine runs treehouse {n['version']}." if n["version"] else "This machine runs treehouse between two releases.")
    for c in n["changes"]:
        print(f"\nWhat changed in {c['version']}")
        for s in c["sections"]:
            print(*([f"{s['title']}:"] if s["title"] else []), *(f"- {i}" for i in s["items"]), sep="\n")
    if n["steps"] and is_t3_owner():
        print("\nStill needed on this machine:")
        for s in n["steps"]:
            print(f"- {s['title']} (box news {s['name']})")


def step_line():
    """For `box status`, "" when there is nothing to do. With `box problems` on an agent has it already."""
    if not is_t3_owner() or sb.problem_agent(CFG):
        return ""
    todo = sbnews.open_steps()
    return "" if not todo else ("The last update needs a step that no program can make: "
                                + "; ".join(f"{d['title']} (`box news {n}` says how)" for n, d in todo[:3])
                                + ". Do it when it fits the conversation, or offer it to the user in one line.")
