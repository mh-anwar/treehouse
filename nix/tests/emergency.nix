{ self, pkgs, lib }:
# The main machine dies and exactly one emergency message reaches the owner, from another machine (lib/sbemergency.py).
# Three real treehouse machines with the real federation, and a stand-in for Telegram's API: `box problems standby`
# gives oakbox its copy, elmbox notices the outage and asks oakbox. Tailscale isn't in the test: a small stand-in says
# who answers a ping, and the minute timer's command is run by hand so the test decides the time.
let
  ips = { birchbox = "100.64.0.1"; elmbox = "100.64.0.3"; oakbox = "100.64.0.2"; };
  cert = pkgs.runCommand "fake-telegram-cert" { nativeBuildInputs = [ pkgs.openssl ]; } ''
    mkdir $out; cd $out
    openssl req -x509 -newkey rsa:2048 -nodes -days 36500 -subj "/CN=test CA" -keyout ca.key -out ca.crt \
      -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign
    openssl req -newkey rsa:2048 -nodes -subj "/CN=api.telegram.org" -keyout key.pem -out req.pem
    printf 'subjectAltName=DNS:api.telegram.org\nauthorityKeyIdentifier=keyid\n' > ext
    openssl x509 -req -in req.pem -CA ca.crt -CAkey ca.key -CAcreateserial -days 36500 -extfile ext -out cert.pem
  '';
  api = pkgs.writeText "fake-telegram.py" ''
    import http.server, json, ssl, time
    class H(http.server.BaseHTTPRequestHandler):
        n = 0
        def do_POST(self):
            method = self.path.rsplit("/", 1)[-1]
            args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if method == "getUpdates":
                time.sleep(2)
            else:
                H.n += 1
                with open("/tmp/calls", "a") as f:
                    f.write(json.dumps([method, args, self.client_address[0]]) + "\n")
            result = {"getUpdates": [], "getMe": {"username": "example_bot"}}.get(method, {"message_id": H.n})
            body = json.dumps({"ok": True, "result": result}).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a):
            pass
    s = http.server.ThreadingHTTPServer(("0.0.0.0", 443), H)
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER); c.load_cert_chain("${cert}/cert.pem", "${cert}/key.pem")
    s.socket = c.wrap_socket(s.socket, server_side=True)
    s.serve_forever()
  '';
  tailscale = pkgs.writeShellScriptBin "tailscale" ''
    peers=""
    for ip in ${lib.concatStringsSep " " (lib.attrValues ips)}; do
      on=false; ${pkgs.iputils}/bin/ping -c1 -W2 $ip >/dev/null 2>&1 && on=true
      peers="$peers''${peers:+,}\"k$ip\":{\"TailscaleIPs\":[\"$ip\"],\"Online\":$on}"
    done
    echo "{\"BackendState\":\"Running\",\"Self\":{\"Online\":true},\"Peer\":{$peers}}"
  '';
  net = ip: {
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = ip; prefixLength = 24; } ];
    networking.firewall.trustedInterfaces = [ "eth1" ];
  };
  machine = name: { ... }: {
    imports = [ self.nixosModules.default (net ips.${name}) ];
    virtualisation = { cores = 2; memorySize = 2048; };
    networking.hostName = name;
    networking.hosts."100.64.0.9" = [ "api.telegram.org" ];
    security.pki.certificateFiles = [ "${cert}/ca.crt" ];
    boot.loader.grub.enable = false;
    environment.etc.tailscale-stand-in.source = "${tailscale}/bin";
    services.treehouse = {
      enable = true;
      owner = "ada";
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      settings = {
        BOXES = lib.concatStringsSep " " (map (n: "${n}=${ips.${n}}") [ "birchbox" "elmbox" "oakbox" ]);
        WEB_BIND = ips.${name}; ADMIN_USERS = "ada"; AUTO_UPDATE = "0"; RECOVERY_ALERT_MIN = "1";
        BOX_ROLE = if name == "birchbox" then "primary" else "secondary";
      };
    };
    services.smartd.enable = lib.mkForce false;
  };
in
pkgs.testers.runNixOSTest {
  name = "treehouse-emergency";
  nodes = (lib.genAttrs [ "birchbox" "elmbox" "oakbox" ] machine) // {
    telegram = { ... }: {
      imports = [ (net "100.64.0.9") ];
      systemd.services.api = { wantedBy = [ "multi-user.target" ]; serviceConfig.ExecStart = "${pkgs.python3}/bin/python3 ${api}"; };
    };
  };
  testScript = ''
    import json
    telegram.start()
    telegram.wait_for_open_port(443)
    boxes = [birchbox, elmbox, oakbox]
    for m in boxes:
        m.start()
    for m in boxes:
        m.wait_for_unit("treehouse-setup.service", timeout=900)
        m.wait_for_unit("sharedbox-web.service")
    CARD = "/etc/sharedbox/emergency/telegram.json"
    TOKEN = "123456789:" + "A" * 35

    def nowhere_else():
        """The bot's sign-in is in the main machine's own file and the standby's copy, and nowhere else at all: logs,
        machine records, accounts' homes (agent history), queues, what the commands print."""
        for m in boxes:
            own = {birchbox: "/etc/sharedbox/telegram-token", oakbox: CARD}.get(m, "")
            found = m.succeed(f"grep -rslF {TOKEN} /etc/sharedbox /var/lib /var/log /var/spool /home /root /tmp /run || true").split()
            assert set(found) <= {own}, (m.name, found)
            m.fail(f"journalctl --no-pager -o cat | grep -qF {TOKEN}")
            m.fail(f"su - ada -c 'box status; box problems; box record {m.name}; box problems standby' 2>&1 | grep -qF {TOKEN}")
            if own:
                m.fail(f"su - ada -c 'cat {own}'")

    def calls(method):
        rows = [json.loads(ln) for ln in telegram.succeed("cat /tmp/calls 2>/dev/null || true").splitlines()]
        return [r for r in rows if r[0] == method]

    def watch(*machines):
        for m in machines:
            m.succeed("PATH=/etc/tailscale-stand-in:$PATH /usr/lib/sharedbox/sharedbox-recovery watch >&2")

    with subtest("the machines know each other; the bot runs on the main one"):
        for _ in range(2):
            for m in boxes:
                m.succeed("/usr/local/sbin/sharedbox-admin fed-sync >&2")
        birchbox.succeed(f"echo {TOKEN} | /usr/local/sbin/sharedbox-admin telegram setup >&2")
        birchbox.succeed("mkdir -p /var/lib/sharedbox/telegram && echo '{\"ada\": {\"chat\": 42, \"notify\": \"all\"}}' > /var/lib/sharedbox/telegram/links.json")
        watch(*boxes)
        for m in boxes:
            m.fail(f"test -e {CARD}")   # off: no copy anywhere

    with subtest("a legacy username-only link cannot authorize standby alerts"):
        birchbox.fail("su - ada -c 'box problems standby oakbox'")
        oakbox.fail(f"test -e {CARD}")
        uid = int(birchbox.succeed("id -u ada"))
        links = {"ada": {"uid": uid, "session": "new-test-link", "chat": 42, "notify": "all"}}
        birchbox.succeed(f"echo '{json.dumps(links)}' > /var/lib/sharedbox/telegram/links.json")

    with subtest("an explicit command gives one machine a copy only root can read"):
        print(birchbox.succeed("su - ada -c 'box problems standby oakbox'"))
        oakbox.succeed(f"test $(stat -c %a:%U {CARD}) = 600:root")
        elmbox.fail(f"test -e {CARD}")
        nowhere_else()

    with subtest("the main machine dies: one message, from the standby"):
        watch(elmbox, oakbox)
        assert not calls("sendMessage")
        birchbox.succeed("sync")   # a machine that has been up for longer than this test's minute
        birchbox.crash()
        for _ in range(12):
            watch(elmbox, oakbox)
            if calls("sendMessage"):
                break
            oakbox.sleep(10)
        for _ in range(2):   # and it stays one message
            watch(elmbox, oakbox)
        sent = calls("sendMessage")
        print(sent)
        assert len(sent) == 1 and sent[0][2] == "100.64.0.2", sent
        assert sent[0][1]["chat_id"] == 42 and "birchbox" in sent[0][1]["text"], sent

    with subtest("an emergency on another machine meanwhile joins that message"):
        elmbox.succeed("echo '{\"id\": \"disk\", \"title\": \"elmbox: disk almost full\", \"text\": \"3% free\"}' | /usr/lib/sharedbox/sharedbox-recovery emergency >&2")
        assert len(calls("sendMessage")) == 1 and "almost full" in calls("editMessageText")[-1][1]["text"]

    with subtest("it comes back: no new message, the old one says so"):
        birchbox.start()
        birchbox.wait_for_unit("sharedbox-web.service", timeout=900)
        watch(elmbox, oakbox)
        assert "is back" not in calls("editMessageText")[-1][1]["text"]   # not yet: it could go away again
        for m in (elmbox, oakbox):   # five minutes later
            state = json.loads(m.succeed("cat /var/lib/sharedbox/recovery/watch.json"))
            assert state["birchbox"]["online_since"], state
            state["birchbox"]["online_since"] -= 310
            m.succeed(f"cat > /var/lib/sharedbox/recovery/watch.json <<'EOF'\n{json.dumps(state)}\nEOF")
        watch(elmbox, oakbox)
        assert len(calls("sendMessage")) == 1, calls("sendMessage")
        assert "birchbox is back" in calls("editMessageText")[-1][1]["text"]

    with subtest("off while the standby is off: its copy goes once it is back"):
        oakbox.succeed("sync")
        oakbox.crash()
        out = birchbox.succeed("su - ada -c 'box problems standby off'")
        print(out)
        assert "Not told yet: oakbox" in out, out
        oakbox.start()
        oakbox.wait_for_unit("treehouse-setup.service", timeout=900)
        birchbox.wait_until_succeeds("timeout 2 bash -c '</dev/tcp/100.64.0.2/8090'", timeout=300)
        oakbox.succeed(f"test -e {CARD}")   # it couldn't know yet
        birchbox.succeed("sed -i 's/\"tried\": [0-9]*/\"tried\": 0/' /var/lib/sharedbox/recovery/standby-sent.json")   # 10 minutes later
        watch(birchbox)
        oakbox.fail(f"test -e {CARD}")

    with subtest("off after a crash that lost the main machine's note of who has the copy"):
        birchbox.succeed("su - ada -c 'box problems standby oakbox'")
        oakbox.succeed(f"test -e {CARD}")
        birchbox.succeed("rm -f /var/lib/sharedbox/recovery/standby-sent.json")
        birchbox.succeed("su - ada -c 'box problems standby off'")
        oakbox.fail(f"test -e {CARD}")
        nowhere_else()
  '';
}
