"""Made-up saved chats (~/me/agents.db) for the History tab: test_history.py and e2e_browser.py read them with the real
code (lib/sbhistory.py)."""

import os

import sbme

ENV = "11111111-2222-3333-4444-555555555555"
THREAD = ENV + "/aaaaaaaa-0000-0000-0000-000000000001"
CHAT = "treebox:claude:c0000000-0000-0000-0000-000000000001"

LONG = "Plan the new shop page. " + "It needs a list of cakes with a photo, a price and what is in them. " * 12


def make(home, now, chats=True):
    """chats=False: an empty history."""
    os.makedirs(home, exist_ok=True)
    sbme.ensure_dir(home)
    con = sbme.connect(sbme.db_path(home))
    if not chats:
        con.close()
        return
    hour, day = 3600, 86400

    def chat(box, agent, sid, cwd, title, ago, said, parent=""):
        """said: (role, text) in order; role "step" = a tool call (name, input, failed)."""
        full, start = f"{box}:{agent}:{sid}", now - ago
        con.execute("INSERT INTO sessions(id,box,agent,session,parent,cwd,title,started,ended,prompts,tool_calls,updated) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    (full, box, agent, sid, parent, cwd, title, start, start + 60 * len(said),
                     sum(r == "user" for r, _ in said), sum(r == "step" for r, _ in said), now))
        for i, (role, x) in enumerate(said):
            if role == "step":
                con.execute("INSERT INTO tool_calls(sid,seq,ts,name,input,output,dur_s,is_error) VALUES(?,?,?,?,?,'',1,?)",
                            (full, i + 1, start + 60 * i, x[0], x[1], x[2]))
            else:
                con.execute("INSERT INTO messages(sid,seq,ts,role,text) VALUES(?,?,?,?,?)",
                            (full, i + 1, start + 60 * i, role, x))

    chat("treebox", "claude", "c0000000-0000-0000-0000-000000000001", "/home/alice/shop", "Fix photo upload", 2 * hour, [
        ("user", "Photos from my phone don't show up in the shop. Can you fix it?"),
        ("thinking", "The upload probably fails on the size."),
        ("assistant", "I'll look at how an upload is stored."),
        ("step", ("Bash", "rg -n upload src", 0)), ("step", ("Bash", "npm test", 1)),
        ("assistant", "**Fixed.** Phone photos were too big, so the upload was dropped.\n\n## What changed\n- `src/upload.ts` "
                      "makes them smaller first\n- a <b>clear</b> message when one can't be read\n\n```sh\nnpm test\n```\n"
                      "| Photo | Before | Now |\n|---|---|---|\n| Phone | lost | **shown** |\n\n"
                      "See [the docs](https://example.net/docs)."),
        ("user", "Great, now do the same for [Thread: Profile pictures; ref=thread_1]"),
        ("assistant", "Done. Profile pictures use the same code now.")])
    con.execute("INSERT INTO t3_threads(box,thread_id,provider,native_id,sid,title,link,created) VALUES(?,?,?,?,?,?,?,?)",
                ("treebox", THREAD.split("/")[1], "claudePool", "c0000000-0000-0000-0000-000000000001",
                 "treebox:claudepool:" + THREAD.split("/")[1], "Fix photo upload", "t3-thread://v2/" + THREAD, now - 2 * hour))
    # T3's own copy of the same chat
    chat("treebox", "claudepool", THREAD.split("/")[1], "/home/alice/shop", "Fix photo upload", 2 * hour + 5,
         [("user", "Photos from my phone don't show up in the shop. Can you fix it?"), ("assistant", "Fixed.")])
    chat("oakbox", "codex", "c0000000-0000-0000-0000-000000000002", "/home/alice/.t3/worktrees/blog/t3-1", "", day + hour,
         [("user", "Make the blog load faster"), ("assistant", "It loads in half the time now: images wait until they show.")])
    chat("treebox", "claude", "c0000000-0000-0000-0000-000000000003", "/home/alice/shop", "Plan the shop page", 12 * day,
         [("user", LONG), ("assistant", "Here is a plan."), ("user", "keep going"), ("assistant", "Finished the plan.")])
    chat("treebox", "claude", "c0000000-0000-0000-0000-000000000004", "/home/alice/shop", "Long talk", 40 * day,
         [x for i in range(45) for x in (("user", f"Question {i + 1}"), ("assistant", f"Answer {i + 1}"))])
    # not chats she had: another agent's, a subagent's, a test in a temp folder, a tool's own prompt over and over
    chat("treebox", "claude", "d0000000-0000-0000-0000-000000000001", "/home/alice/shop", "Review the upload fix", hour, [
        ("user", '[T3 Code: the agent in T3 thread "x" sent this message, not the user.]\n\nReview the upload fix, reply ok'),
        ("assistant", "ok")])
    chat("treebox", "claude-sub", "d0000000-0000-0000-0000-000000000002", "/home/alice/shop", "", hour,
         [("user", "find upload"), ("assistant", "found")], parent=CHAT)
    chat("treebox", "claude", "d0000000-0000-0000-0000-000000000003", "/tmp/try/wd", "", hour, [("user", "reply ok")])
    for i in range(6):
        chat("treebox", "claude", f"e0000000-0000-0000-0000-00000000000{i}", "/home/alice/bot", "", day,
             [("user", f"You are the painter of shop number {i}: draw a cake"), ("assistant", "drawn")])
    con.commit()
    con.close()

