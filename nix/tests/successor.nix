{ self, pkgs, lib }:
let
  # Shorten only the guest package. No runtime switch for shorter permits.
  pkg = self.packages.x86_64-linux.treehouse.overrideAttrs (_: {
    postInstall = ''
      rm "$out/lib/systemd/system/sharedbox-gate.service" "$out/lib/systemd/system/sharedbox-cloudflared.service"
    '';
    postPatch = ''
      sed -i 's/^PERMIT_S = 420.0/PERMIT_S = 12.0/;s/^STOP_S = 90.0/STOP_S = 6.0/;s/^WAIT_S = 600.0/WAIT_S = 24.0/' lib/sbsuccessor.py
      sed -i 's/time.sleep(30 if node.main == me else 15)/time.sleep(2)/' lib/sharedbox-successor
    '';
  });
  fixture = pkgs.writeShellScript "fixture" ''
    exec ${pkgs.python3}/bin/python3 ${./successor-fixture.py} "$@"
  '';
  machine = { ... }: {
    virtualisation = { memorySize = 1024; diskSize = 16384; };
    networking.firewall.allowedTCPPorts = [ 8092 8095 ];
    users.users.ada.isNormalUser = true;
    environment.systemPackages = [ pkgs.python3 pkgs.openssh pkgs.sqlite pkgs.curl ];
    systemd.packages = [ pkg ];
    systemd.tmpfiles.rules = [
      "L+ /usr/lib/sharedbox - - - - ${pkg}/lib/sharedbox"
      "L+ /usr/bin/python3 - - - - ${pkgs.python3}/bin/python3"
      "L+ /usr/bin/env - - - - ${pkgs.coreutils}/bin/env"
      "L+ /usr/local/bin/t3 - - - - ${fixture}"
      "L+ /opt/sharedbox/agents/t3/current - - - - 1.2.3"
    ];
    systemd.services.sharedbox-gate.serviceConfig.ExecStart = lib.mkForce "${fixture} gate";
    systemd.services.sharedbox-cloudflared.serviceConfig.ExecStart = "${fixture} connector";
    systemd.services.edge.serviceConfig.ExecStart = "${fixture} edge";
    systemd.services.referee.serviceConfig.ExecStart = "${pkg}/lib/sharedbox/sharedbox-witness";
  };
in pkgs.testers.runNixOSTest {
  name = "successor";
  nodes = { birchbox = machine; oakbox = machine; referee = machine; };
  testScript = ''
    start_all()
    cmd = "${fixture}"
    check = "curl -fsS -H 'Host: example.net' -H 'Cookie: CF_Authorization=fixture' http://127.0.0.1:8091"
    writer = "systemctl is-active sharedbox-successor-t3.service"
    keys = []
    for m in (birchbox, oakbox, referee):
        m.wait_for_unit("multi-user.target")
        m.succeed("mkdir -p /etc/sharedbox/{fed,witness} /var/lib/sharedbox/{fed,successor} /run/sharedbox")
        key = "/etc/sharedbox/" + ("witness/witness_ed25519" if m == referee else "fed/box_ed25519")
        m.succeed('ssh-keygen -q -N "" -t ed25519 -f ' + key)
        keys.append(m.succeed("cut -d' ' -f1,2 " + key + ".pub").strip())
    register = cmd + " register " + " ".join("'" + k + "'" for k in keys)
    referee.succeed(register, "systemctl start referee edge")
    referee.wait_for_open_port(8095, timeout=30)
    for m in (birchbox, oakbox):
        m.succeed("touch /etc/sharedbox/cloudflared.env", """cat >/etc/sharedbox/sharedbox.conf <<'CONF'
    ADMIN_USERS=ada
    BOXES=birchbox=100.64.0.1 oakbox=100.64.0.2
    SUCCESSOR_WITNESS=http://referee:8095
    SUCCESSOR_MODE=watch
    SUCCESSOR_WAIT_MIN=0.4
    GATE_BACKEND_HOST=127.0.0.1
    OWNER_T3_PORT=4100
    OWNER_SITE_T3=4200 /home/ada/site
    PUBLIC_MODE=cloudflare
    PUBLIC_URL=https://example.net
    CF_TEAM_DOMAIN=example.cloudflareaccess.com
    CF_ACCESS_AUD=aaaaaaaaaaaaaaaaaaaa
    CF_TUNNEL_ID=fixture
    CF_OWNER_EMAILS=ada@example.net
    CONF""")
        m.succeed("su - ada -c 'umask 077; " + cmd + " seed'", register, "systemctl start sharedbox-successor")
        m.wait_until_succeeds("grep -q birchbox /run/sharedbox/successor-watch.json", timeout=30)
        m.fail(writer)
    for m in (oakbox, birchbox):
        m.succeed(cmd + " arm")
    referee.wait_until_succeeds(check + "/history | grep saved", timeout=50)
    referee.succeed(check + "/later | grep later")
    oakbox.fail("systemctl is-active sharedbox-cloudflared")
    birchbox.succeed("systemctl stop sharedbox-successor")
    oakbox.wait_until_succeeds("test $(cut -d. -f1 /proc/uptime) -gt " + str(int(float(oakbox.succeed("cut -d' ' -f1 /proc/uptime"))) + 27))
    oakbox.fail(writer)
    birchbox.succeed("systemctl start sharedbox-successor")
    referee.wait_until_succeeds(check + "/history | grep later", timeout=35)
    referee.succeed("systemctl stop referee")
    birchbox.wait_until_fails(writer, timeout=25)
    oakbox.fail(writer)
    referee.fail(check + "/history")
    referee.succeed("systemctl start referee")
    referee.wait_until_succeeds(check + "/history | grep later", timeout=35)
    # Losing the network and the renewal daemon together must still close the writer.
    birchbox.succeed("ip link set eth1 down", "systemctl kill -s STOP --kill-whom=main sharedbox-successor")

    birchbox.wait_until_fails(writer, timeout=25)
    oakbox.fail(writer)
    birchbox.succeed("sync")
    birchbox.crash()
    referee.wait_until_succeeds(check + "/history | grep saved", timeout=70)
    referee.fail(check + "/history | grep later", "curl -f http://127.0.0.1:8091/history")
    birchbox.start()
    birchbox.wait_for_unit("multi-user.target")
    birchbox.wait_until_succeeds("grep -q oakbox /var/lib/sharedbox/successor/notice.json", timeout=35)
    birchbox.fail(writer)
    birchbox.succeed("grep -q 'changed after the copy' /var/lib/sharedbox/successor/notice.json",
                     "grep -q oakbox /var/lib/sharedbox/fed/machines.json")
    birchbox.succeed("sqlite3 /home/ada/site/.t3/userdata/statev2.sqlite 'select * from work' | grep later")
    oakbox.succeed("grep -q capture /var/lib/sharedbox/successor/notice.json")
  '';
}
