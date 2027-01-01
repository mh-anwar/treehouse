{ self, pkgs, lib, installer ? false, previousPackage ? null }:
assert previousPackage == null || installer;
# The installer path stages a code before first setup and joins a pair of linked machines.
# The CLI path joins three linked ones and leaves again (docs/joining.md): real treehouse machines, their own
# units, website, SSH and accounts. One of the three is off meanwhile, the new one loses power half way, and another computer in
# the network tries with a guessed code, with the real one afterwards, and with the removed machine's place. Tailscale isn't in the
# test: a stand-in says each machine's address and who answers a ping.
let
  ips = { birchbox = "100.64.0.1"; oakbox = "100.64.0.2"; cedarbox = "100.64.0.9"; }
    // lib.optionalAttrs (!installer) { elmbox = "100.64.0.3"; };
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
  candidate = self.packages.${pkgs.stdenv.hostPlatform.system}.treehouse;
  machine = name: { config, ... }: {
    imports = [ self.nixosModules.default (net ips.${name}) ];
    virtualisation = { cores = 2; memorySize = 2048; };
    virtualisation.restrictNetwork = lib.mkIf installer true;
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
      # the list of machines and the role are what this test changes: never fixed here
      settings = { WEB_BIND = ips.${name}; AUTO_UPDATE = "0"; };
    };
    services.smartd.enable = lib.mkForce false;
    # Only the joining machine starts on the previous release. Both system closures
    # stay available in the guest throughout switching and recovery.
    services.treehouse.package = lib.mkIf (name == "cedarbox" && previousPackage != null) previousPackage;
    specialisation.upgrade = lib.mkIf (name == "cedarbox" && previousPackage != null) {
      configuration.services.treehouse.package = lib.mkForce candidate;
    };
    # The isolated LAN deliberately cannot download tools. Exercise the actual
    # first-start and state updates without scheduling unrelated internet retries.
    systemd.services.treehouse-tools-first.enable = lib.mkIf installer false;

    # Rehearse just the USB installer's handoff. The disposable guest is the target root.
    # The LAN is up for the two real preflight checks, and join-run must wait for setup.
    systemd.services.treehouse-setup.preStart = lib.mkIf (installer && name == "cedarbox") ''
      if ! test -e /etc/sharedbox/sharedbox.conf; then
        export TREEHOUSE_ZONEINFO=${pkgs.tzdata}/share/zoneinfo
        ssh-keygen -q -t ed25519 -N "" -f /run/test-owner
        ${pkgs.python3}/bin/python3 - <<'PY'
      import importlib.machinery, importlib.util, json
      from pathlib import Path
      tool = "${config.services.treehouse.package}/share/treehouse/src/nix/tools/treehouse-install"
      loader = importlib.machinery.SourceFileLoader("treehouse_install", tool)
      ti = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
      loader.exec_module(ti)
      ti.MNT, ti.AUTO = "", "/run/test-answers"
      invite = Path("/tmp/shared/invite.json")
      ti.write(ti.AUTO, json.dumps(dict(host="cedarbox", owner="ada", zone="UTC",
               keys=[Path("/run/test-owner.pub").read_text()], join_code=json.loads(invite.read_text())["code"])), 0o600)
      invite.unlink()
      answers = ti.auto_answers()
      Path(ti.AUTO).unlink()
      for _ in range(2):
          assert ti.try_code(answers) == (True, "birchbox")
      answers["membership"] = ti.linked(answers)
      ti.write_settings(answers)
      ti.write_join(answers)
      PY
        cd /etc/sharedbox
        test "$(stat -c %a:%U fed)" = 700:root
        test "$(stat -c %a:%U fed/join.json)" = 600:root
        grep -qx BOX_ROLE=secondary sharedbox.conf
        grep -qx JOIN_MODE=closed sharedbox.conf
      fi
    '';
  };
  # what any other computer in the network can send
  stranger = pkgs.writeText "stranger.py" ''
    import json, sys
    sys.path.insert(0, "${../../lib}")
    import sbjoin
    code, name, ip = sys.argv[1], sys.argv[2], sys.argv[3]
    key = open("/root/key.pub").read()
    doc, why = sbjoin.ask("join", code, name, ip, key=key, key_path="/root/key")
    print(json.dumps({"doc": doc, "why": why}))
  '';
in
pkgs.testers.runNixOSTest {
  name = if installer then "treehouse-installer-join" else "treehouse-joining";
  nodes = (lib.genAttrs (lib.attrNames ips) machine) // lib.optionalAttrs (!installer) {
    stranger = { ... }: {
      imports = [ (net "100.64.0.66") ];
      virtualisation.memorySize = 512;
      environment.systemPackages = [ pkgs.python3 pkgs.openssh pkgs.curl ];
    };
  };
  testScript = { nodes, ... }: ''
    import json
    IPS = json.loads('${builtins.toJSON ips}')
    before = {"birchbox": birchbox, "oakbox": oakbox}
  '' + (if installer then ''
    initial = list(before.values())
    for m in initial:
        m.start()
  '' else ''
    before["elmbox"] = elmbox
    initial = [*before.values(), cedarbox]
    start_all()
    stranger.succeed("ssh-keygen -q -t ed25519 -N ''' -f /root/key")

    def stranger_tries(code, name="cedarbox"):
        return json.loads(stranger.succeed(f"python3 ${stranger} {code} {name} 100.64.0.66"))

  '') + ''
    for m in initial:
        m.wait_for_unit("treehouse-setup.service", timeout=900)
        m.wait_for_unit("sharedbox-web.service")

    def box(m, args, stdin=""):
        """(exit code, output) of the owner account's `box ARGS`."""
        return m.execute(f"printf %s '{stdin}' | su - ada -c 'box {args}'", timeout=1200)

    def boxes(m):
        return set(json.loads(box(m, "friends boxes --json")[1])["boxes"])

    def wait_for_links():
        birchbox.wait_until_succeeds("su - ada -c 'box machines check cedarbox --json' | grep -q '\"complete\": true'", timeout=900)

    def trusted(m):
        return set(m.succeed("cut -d' ' -f1 /etc/sharedbox/fed/allowed_signers").split())

    with subtest("existing linked machines with a friend"):
        line = " ".join(f"{n}={IPS[n]}" for n in before)
        for n, m in before.items():
            code, out = box(m, f'friends boxes "{line}" --json')
            assert code == 0, out
            if n != "birchbox":
                m.succeed("sed -i 's/^BOX_ROLE=.*/BOX_ROLE=secondary/' /etc/sharedbox/sharedbox.conf")
        birchbox.succeed("ssh-keygen -q -t ed25519 -N ''' -f /tmp/k && sharedbox-admin add dave --key \"$(cat /tmp/k.pub)\" >&2")
        for _ in range(2):
            for m in before.values():
                m.succeed("sharedbox-admin fed-sync >&2")
        assert trusted(oakbox) == set(before) - {"oakbox"}, trusted(oakbox)
        oakbox.succeed("id dave")

  '' + (if installer then ''
    with subtest("an unattended installer joins on first boot without a CLI join"):
        # Only the isolated driver share carries the one-use invite, never the store or a command line.
        birchbox.succeed("umask 077; su - ada -c 'box machines add cedarbox --json' > /tmp/shared/invite.json")
        cedarbox.start()
        cedarbox.wait_for_unit("treehouse-setup.service", timeout=900)
        cedarbox.wait_until_succeeds("id dave", timeout=300)
        wait_for_links()
        assert "cedarbox" in trusted(oakbox)

    def check_secondary():
        cedarbox.wait_until_succeeds("test ! -e /tmp/shared/invite.json && test ! -e /etc/sharedbox/fed/join.json", timeout=60)
        cedarbox.succeed("grep -qx BOX_ROLE=secondary /etc/sharedbox/sharedbox.conf")
        birchbox.succeed("sharedbox-successor may-run site")
        assert cedarbox.execute("sharedbox-successor may-run site")[0] == 1
        assert trusted(cedarbox) == set(before)
        cedarbox.wait_until_succeeds("su - dave -c 'ssh -o BatchMode=yes oakbox hostname' | grep -qx oakbox", timeout=400)
        return cedarbox.succeed("ssh-keygen -lf /etc/sharedbox/fed/box_ed25519.pub")

    with subtest("the joined machine keeps its identity and role after a restart"):
        identity = check_secondary()
        cedarbox.shutdown()
        cedarbox.start()
        cedarbox.wait_for_unit("treehouse-setup.service", timeout=900)
        assert check_secondary() == identity
  '' + lib.optionalString (previousPackage != null) ''
    with subtest("switch the joined system to the candidate and back"):
        original = cedarbox.succeed("readlink -f /run/current-system").strip()
        updated = "${nodes.cedarbox.specialisation.upgrade.configuration.system.build.toplevel}"
        assert original != updated
        cedarbox.succeed("test $(readlink -f /usr/lib/sharedbox) = ${previousPackage}/lib/sharedbox")
        cedarbox.succeed("su - dave -c 'echo preserved > ~/before-upgrade'")
        for system, pkg in [(updated, "${candidate}"), (original, "${previousPackage}")]:
            cedarbox.succeed(f"{system}/bin/switch-to-configuration test 2>&1", timeout=900)
            cedarbox.wait_for_unit("treehouse-setup.service", timeout=900)
            cedarbox.succeed(f"test $(readlink -f /run/current-system) = {system}")
            cedarbox.succeed(f"test $(readlink -f /usr/lib/sharedbox) = {pkg}/lib/sharedbox")
            cedarbox.succeed("su - dave -c 'grep -qx preserved ~/before-upgrade'")
            assert check_secondary() == identity
            wait_for_links()
  '' else ''
    with subtest("a peer observes a dashboard crash and automatic recovery while the network stays up"):
        def observe():
            data = birchbox.succeed("/usr/lib/sharedbox/sharedbox-health sample >&2 && tail -1 /var/lib/sharedbox/health/metrics.jsonl")
            return json.loads(data)["dashboards"]
        assert observe()["oakbox"]
        oakbox.succeed("systemctl kill --signal=SIGKILL sharedbox-web.service")
        seen = observe()
        assert seen["birchbox"] and not seen["oakbox"], seen
        birchbox.wait_until_succeeds("curl -fsS --max-time 3 http://100.64.0.2:8090/healthz", timeout=60)
        assert observe()["oakbox"]

    with subtest("nobody can join while no code is waiting"):
        assert stranger.succeed("curl -s -o /dev/null -w %{http_code} -d '{}' http://100.64.0.1:8090/api/peer/join") == "404"

    with subtest("a code, shown once and kept nowhere"):
        code, out = box(birchbox, "machines add cedarbox --json")
        assert code == 0, out
        CODE = json.loads(out)["code"]
        bare = CODE.replace("-", "")
        birchbox.succeed("sync")
        birchbox.fail(f"grep -rslE '{CODE}|{bare}' /etc/sharedbox /var/lib/sharedbox /var/log /home /tmp")
        birchbox.fail(f"journalctl --no-pager -o cat | grep -qE '{CODE}|{bare}'")
        birchbox.fail("su - dave -c 'cat /var/lib/sharedbox/fed/joins.json'")
        birchbox.fail("su - dave -c 'cat /var/lib/sharedbox/fed/joins-view.json'")
        assert box(oakbox, "machines add pinebox")[0] != 0      # only on the main machine
        birchbox.fail("su - dave -c 'box machines add pinebox'")

    with subtest("a guessed code gets nowhere"):
        got = stranger_tries(birchbox.succeed("python3 -c 'import sys; sys.path.insert(0, \"/usr/lib/sharedbox\"); import sbjoin; print(sbjoin.new_code(\"100.64.0.1\"))'").strip())
        assert got["doc"] is None and "doesn't accept" in got["why"], got
        assert boxes(birchbox) == set(before)

    with subtest("it joins, over a power cut, while one machine is off"):
        elmbox.succeed("sync")
        elmbox.crash()
        cedarbox.succeed("systemctl stop sharedbox-join.path")
        code, out = box(cedarbox, "machines join", CODE + "\n")
        assert code == 0, out
        cedarbox.succeed("test $(stat -c %a:%U /etc/sharedbox/fed/join.json) = 600:root || test ! -e /etc/sharedbox/fed/join.json; sync")
        cedarbox.crash()
        cedarbox.start()
        code, out = box(birchbox, "machines joining cedarbox --follow")
        print(out)
        assert code == 3 and "elmbox is off" in out, (code, out)        # joined, but one is missing: not a plain success
        cedarbox.wait_until_fails("test -e /etc/sharedbox/fed/join.json", timeout=300)
        for m in (birchbox, oakbox, cedarbox):
            m.wait_until_succeeds("grep -q '^BOXES=.*cedarbox=100.64.0.9' /etc/sharedbox/sharedbox.conf", timeout=300)
        assert trusted(cedarbox) == set(before) and "cedarbox" in trusted(oakbox)
        code, out = box(birchbox, "machines check oakbox")      # and nothing else is
        assert code == 3 and out.count("Missing:") == 1 and "elmbox is off" in out, (code, out)

    with subtest("accounts, and SSH between the machines"):
        cedarbox.wait_until_succeeds("id dave", timeout=300)
        for frm, to in ((birchbox, "cedarbox"), (oakbox, "cedarbox"), (cedarbox, "oakbox"), (cedarbox, "birchbox")):
            frm.wait_until_succeeds(f"su - dave -c 'ssh -o BatchMode=yes {to} hostname' | grep -qx {to}", timeout=400)
        birchbox.wait_until_succeeds("su - ada -c 'ssh -o BatchMode=yes cedarbox hostname' | grep -qx cedarbox", timeout=400)
        cedarbox.fail("su - ada -c 'ssh -o BatchMode=yes -o StrictHostKeyChecking=no 100.64.0.1 true'")   # not asked for

    with subtest("the same code once more"):
        got = stranger_tries(CODE)
        assert got["doc"]["ok"] is False and "already" in got["doc"]["error"], got
        out = box(birchbox, "machines joining cedarbox")[1]
        assert "Another computer (100.64.0.66)" in out, out
        assert "Two computers used the code" in box(birchbox, "msg")[1], box(birchbox, "msg")

    with subtest("the machine that was off catches up by itself"):
        elmbox.start()
        elmbox.wait_until_succeeds("grep -q '^BOXES=.*cedarbox=100.64.0.9' /etc/sharedbox/sharedbox.conf", timeout=900)
        wait_for_links()
        code, out = box(birchbox, "machines joining cedarbox --json")
        assert json.loads(out)["state"] == "joined", out

    with subtest("removed everywhere"):
        assert "Nothing was removed" in box(birchbox, "machines remove cedarbox 2>&1")[1]
        # A personal known_hosts entry records a visit. It grants no access and must survive removal.
        birchbox.succeed("su - ada -c 'echo \"# cedarbox personal note\" >> ~/.ssh/known_hosts'")
        removed_key = cedarbox.succeed("cut -d' ' -f2 /home/dave/.ssh/id_treehouse.pub").strip()
        assert len(removed_key) > 30
        birchbox.succeed(f"grep -Fq '{removed_key}' /home/dave/.ssh/authorized_keys")
        # Simulate a lost local record after the SSH files were installed. Keep the signed rosters.
        for m in (birchbox, cedarbox):
            m.succeed("""python3 - <<'PY'
    import json, os
    path = "/var/lib/sharedbox/fed/state.json"
    with open(path) as f:
        state = json.load(f)
    state["applied"].clear()
    with open(path + ".test", "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as f:
        json.dump(state, f)
    os.replace(path + ".test", path)
    PY""")
        code, out = box(birchbox, "machines remove cedarbox --yes --json")
        print(out)
        assert code == 0 and json.loads(out)["told"], out
        for m in before.values():
            m.wait_until_fails("grep -rq cedarbox /etc/sharedbox/fed/allowed_signers", timeout=400)
            m.wait_until_fails("grep -q 'BOXES=.*cedarbox' /etc/sharedbox/sharedbox.conf", timeout=60)
            # Check actual key material even if its label changed. Report paths only, and never
            # count a read error as proof. A file that was never needed may be absent.
            m.wait_until_succeeds(
                "for f in /home/{dave,ada}/.ssh/{authorized_keys,config,treehouse_known_hosts}; do "
                "test -e \"$f\" || continue; rc=0; "
                f"grep -Fl -e cedarbox -e 100.64.0.9 -e '{removed_key}' \"$f\" >&2 || rc=$?; "
                "test $rc -eq 1 || exit 1; done", timeout=400)
        birchbox.succeed("grep -Fxq '# cedarbox personal note' /home/ada/.ssh/known_hosts")
        cedarbox.wait_until_succeeds("grep -qx 'BOXES=' /etc/sharedbox/sharedbox.conf && grep -qx BOX_ROLE=primary /etc/sharedbox/sharedbox.conf")
        cedarbox.fail("test -s /etc/sharedbox/fed/allowed_signers")
        cedarbox.wait_until_fails("grep -rqE 'birchbox|oakbox|elmbox' /home/dave/.ssh/authorized_keys /home/dave/.ssh/config", timeout=400)
        cedarbox.fail("su - dave -c 'ssh -o BatchMode=yes -o StrictHostKeyChecking=no 100.64.0.2 true'")
        cedarbox.succeed("test $(curl -s -o /dev/null -w %{http_code} http://100.64.0.2:8090/api/peer/roster) = 403")
  '');
}
