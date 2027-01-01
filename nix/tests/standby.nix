{ self, pkgs, lib }:
# Pull a history over a real SSH link and recover with the main machine powered off.
let
  ips = { birchbox = "100.64.0.1"; oakbox = "100.64.0.2"; };
  net = ip: {
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = ip; prefixLength = 24; } ];
    networking.firewall.trustedInterfaces = [ "eth1" ];
  };
  tailscale = ip: pkgs.writeShellScriptBin "tailscale" ''
    case "$1" in
      ip) echo ${ip} ;;
      status)
        peers=""
        for i in ${lib.concatStringsSep " " (lib.attrValues ips)}; do
          [ $i = ${ip} ] && continue
          on=false; ${pkgs.iputils}/bin/ping -c1 -W1 $i >/dev/null 2>&1 && on=true
          peers="$peers''${peers:+,}\"k$i\":{\"TailscaleIPs\":[\"$i\"],\"Online\":$on}"
        done
        echo "{\"BackendState\":\"Running\",\"Self\":{\"Online\":true,\"TailscaleIPs\":[\"${ip}\"]},\"Peer\":{$peers}}" ;;
      *) exit 1 ;;
    esac
  '';
  machine = name: { ... }: {
    imports = [ self.nixosModules.default (net ips.${name}) ];
    virtualisation = { diskSize = 12288; cores = 2; memorySize = 2048; };
    networking.hostName = name;
    environment.systemPackages = [ (lib.hiPrio (tailscale ips.${name})) ];
    boot.loader.grub.enable = false;
    services.treehouse = {
      enable = true;
      owner = "ada";
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      settings = {
        WEB_BIND = ips.${name}; AUTO_UPDATE = "0";
        BOXES = "birchbox=100.64.0.1 oakbox=100.64.0.2";
        BOX_ROLE = if name == "birchbox" then "primary" else "secondary";
      };
    };
    services.smartd.enable = lib.mkForce false;
  };
in
pkgs.testers.runNixOSTest {
  name = "treehouse-standby";
  nodes = lib.genAttrs (lib.attrNames ips) machine;
  testScript = ''
    import json
    start_all()
    for m in (birchbox, oakbox):
        m.wait_for_unit("treehouse-setup.service", timeout=900)
        m.wait_for_unit("sshd.service")
    with subtest("the standby can restore verified history while the original machine is off"):
        # Standby access is deliberate. Joining does not grant SSH access back into the main account.
        oakbox.succeed("su - ada -c 'mkdir -p ~/.ssh && ssh-keygen -q -N \"\" -t ed25519 -f ~/.ssh/standby'")
        key = oakbox.succeed("cat /home/ada/.ssh/standby.pub").strip()
        host = birchbox.succeed("cat /etc/ssh/ssh_host_ed25519_key.pub").strip()
        birchbox.succeed(f"install -d -m700 -o ada -g users /home/ada/.ssh; echo '{key}' >> /home/ada/.ssh/authorized_keys; chown ada /home/ada/.ssh/authorized_keys")
        oakbox.succeed(f"echo '100.64.0.1 {host}' >> /home/ada/.ssh/known_hosts; chown ada /home/ada/.ssh/known_hosts")
        oakbox.succeed("printf 'Host 100.64.0.1 birchbox\\n  IdentityFile ~/.ssh/standby\\n' >> /home/ada/.ssh/config; chown ada /home/ada/.ssh/config")
        birchbox.succeed("""su - ada -c 'mkdir -p ~/.t3/userdata && python3 -' <<'PY'
    import sqlite3
    db = sqlite3.connect(".t3/userdata/statev2.sqlite")
    db.executescript("CREATE TABLE projection_projects(project_id,deleted_at); INSERT INTO projection_projects VALUES(1,NULL);"
                     "CREATE TABLE orchestration_v2_projection_threads(thread_id,project_id,deleted_at);"
                     "INSERT INTO orchestration_v2_projection_threads VALUES(1,1,NULL);"
                     "CREATE TABLE orchestration_v2_projection_messages(thread_id,role);"
                     "INSERT INTO orchestration_v2_projection_messages VALUES(1,'user');")
    PY""")
        oakbox.succeed("su - ada -c 'ssh -o BatchMode=yes -o StrictHostKeyChecking=yes 100.64.0.1 hostname'")
        for _ in range(2):
            for m in (birchbox, oakbox):
                m.succeed("sharedbox-admin fed-sync >&2")
        oakbox.fail("su - ada -c 'box copies enable oakbox'")
        oakbox.succeed("su - ada -c 'box copies enable birchbox'")
        oakbox.wait_until_succeeds("test -s /var/lib/sharedbox/t3-standby.json", timeout=30)
        oakbox.wait_until_fails("systemctl is-active sharedbox-t3-standby.service", timeout=90)
        state = json.loads(oakbox.succeed("cat /var/lib/sharedbox/t3-standby.json"))
        assert state["state"] == "saved" and state["source"] == "birchbox", state
        oakbox.succeed("su - ada -c 'box copies check birchbox --json'")
        oakbox.succeed("useradd -m dave")
        oakbox.fail("su - dave -c 'box copies check birchbox'")
        oakbox.fail("su - dave -c 'box copies refresh'")
        oakbox.fail("su - ada -c 'box copies refresh'")
        # A slow copy can have an old start time and still have just finished.
        def age_field(field):
            oakbox.succeed("python3 - <<'PY'\nimport json\np='/var/lib/sharedbox/t3-standby.json'\n"
                           f"s=json.load(open(p))\ns['{field}']-=1201\njson.dump(s, open(p,'w'))\nPY")
        age_field("attempt")
        oakbox.fail("su - ada -c 'box copies refresh'")
        age_field("finished")
        # Keep the first transfer on the legacy journal. Refresh from a WAL
        # database and check that recovery includes the later message.
        birchbox.succeed("""su - ada -c 'python3 -' <<'PY'
    import sqlite3
    db = sqlite3.connect(".t3/userdata/statev2.sqlite")
    assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
    db.execute("INSERT INTO orchestration_v2_projection_messages VALUES(1,'assistant')")
    db.commit()
    PY""")
        oakbox.succeed("su - ada -c 'box copies refresh'")
        oakbox.wait_until_fails("systemctl is-active sharedbox-t3-standby.service", timeout=90)
        latest = json.loads(oakbox.succeed("cat /var/lib/sharedbox/t3-standby.json"))
        assert latest["state"] == "saved" and latest["saved"] > state["saved"], latest
        assert latest["drill"] == {"ok": True, "capture": latest["saved"]}, latest
        oakbox.fail("su - dave -c 'box copies disable'")
        oakbox.succeed("su - ada -c 'box copies disable'")
        birchbox.crash()
        result = json.loads(oakbox.succeed("su - ada -c 'box copies recover birchbox --json'"))
        assert result["ok"] and "/.treehouse-standby/birchbox/recovered-" in result["home"], result
        saved_db = result["home"] + "/.t3/userdata/statev2.sqlite"
        oakbox.succeed(f"""su - ada -c 'python3 -' <<'PY'
    import sqlite3
    db = sqlite3.connect("file:{saved_db}?mode=ro", uri=True)
    assert db.execute("SELECT role FROM orchestration_v2_projection_messages ORDER BY rowid").fetchall() == [('user',), ('assistant',)]
    PY""")
  '';
}
