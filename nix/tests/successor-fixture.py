"""Disposable histories, simulated Access and a tiny SQLite writer for the three VM test."""
import asyncio
import http.client
import http.server
import os
import runpy
import socket
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, "/usr/lib/sharedbox")
import sbcommon as sb
import sbfed
import sbsuccessorsite as site
import sbt3standby as standby
import sbwitness

me = socket.gethostname()
cfg = sb.load_config()
op = sys.argv[1]
if op == "gate":
    gate = runpy.run_path("/usr/lib/sharedbox/sharedbox-gate")

    class Access:
        def verify(self, token):
            if token != "fixture":
                import sbaccess
                raise sbaccess.InvalidToken("invalid")
            return {"email": "ada@example.net", "exp": 4e9}

    async def start():
        gate["cf_claims"].__globals__["VERIFIER"] = Access()
        server = await asyncio.start_server(gate["client"], "127.0.0.1", 8091)
        await server.serve_forever()

    asyncio.run(start())
elif op in ("edge", "connector"):
    # A single outside URL, forwarded through whichever machine has a running connector.
    class Proxy(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            targets = [("birchbox", 8092), ("oakbox", 8092)] if op == "edge" else [("127.0.0.1", 8091)]
            for host, port in targets:
                conn = http.client.HTTPConnection(host, port, timeout=1)
                try:
                    conn.request("GET", self.path, headers=dict(self.headers))
                    reply = conn.getresponse()
                    body = reply.read()
                except (OSError, http.client.HTTPException):
                    continue
                finally:
                    conn.close()
                self.send_response(reply.status)
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(503)

    http.server.HTTPServer(("127.0.0.1", 8091) if op == "edge" else ("", 8092), Proxy).serve_forever()
elif op == "serve":
    db = sqlite3.connect(Path(sys.argv[3]) / "userdata/statev2.sqlite")

    class Writer(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/later":
                db.execute("insert into work values ('later')")
                db.commit()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(str(db.execute("select * from work").fetchall()).encode())

    http.server.HTTPServer(("127.0.0.1", int(os.environ["T3CODE_PORT"])), Writer).serve_forever()
elif op == "seed":
    home = Path.home()
    for folder in (home / "site/.t3/userdata", home / ".treehouse-standby/birchbox"):
        folder.mkdir(parents=True)
        path = folder / "statev2.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE projection_projects(project_id, deleted_at);
                CREATE TABLE orchestration_v2_projection_threads(thread_id, project_id, deleted_at);
                CREATE TABLE orchestration_v2_projection_messages(thread_id, role);
                INSERT INTO projection_projects VALUES ('p', NULL);
                INSERT INTO orchestration_v2_projection_threads VALUES ('t', 'p', NULL);
                INSERT INTO orchestration_v2_projection_messages VALUES ('t', 'user');
                CREATE TABLE work(value);
                INSERT INTO work VALUES ('saved');
            """)
        os.setxattr(path, standby.LABEL, f"birchbox {path.stat().st_mtime_ns} {standby.backup.sha(path)}".encode())
elif op == "register":
    keys = dict(zip(["birchbox", "oakbox"], sys.argv[2:4]))
    if me == "referee":
        Path("/etc/sharedbox/witness/allowed_signers").write_text(
            "".join(sbfed.signer_line(sbwitness.member_id(k), k) + "\n" for k in keys.values()))
    else:
        Path("/etc/sharedbox/fed/allowed_signers").write_text(
            "".join(sbfed.signer_line(n, k) + "\n" for n, k in keys.items()))
        sbwitness.write_signers(sys.argv[4])
        if me == "birchbox":
            ids = [sbwitness.member_id(k) for k in keys.values()]
            assert site.request(cfg, me, "/bootstrap", {"main": ids[0], "members": ids})["ok"]
        else:
            sb.set_config({"BOX_ROLE": "secondary", "SUCCESSOR_COPIES": "on", "SUCCESSOR_STANDBY": me})
            sb.write_json("/var/lib/sharedbox/t3-standby.json", dict(source="birchbox", standby=me,
                          state="saved", saved=int(time.time())))
elif op == "arm":
    import sbadminsuccessor
    reply = sbadminsuccessor.successor_action(cfg, {"op": "on"}, "ada")
    assert reply["ok"], reply
