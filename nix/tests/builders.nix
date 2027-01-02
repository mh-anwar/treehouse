{ self, pkgs, lib }:
# Nix builds on the other machine (nix/parts/builders.nix, lib/sbnixremote.py), with the real federation: two
# machines list each other in BOXES, fed-sync exchanges the keys, and an ordinary account's builds go to the bigger
# one. Also: what that account can't do with it, a machine that is off, and one that dies during a build.
let
  machine = name: cores: { pkgs, ... }: let ip = if name == "birchbox" then "100.64.0.1" else "100.64.0.2"; in {
    imports = [ self.nixosModules.default ];
    virtualisation.diskSize = 8192; # the 1 GiB default can never have 4 GiB free for incoming builds
    virtualisation = { inherit cores; memorySize = if cores == 1 then 2048 else 6144; writableStore = true; };
    networking.hostName = name;
    # Tailscale's address range, on the test network
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [
      { address = ip; prefixLength = 24; }
    ];
    networking.firewall.trustedInterfaces = [ "eth1" ];
    boot.loader.grub.enable = false;
    services.treehouse = {
      enable = true;
      owner = "ada";
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      settings = {
        BOXES = "birchbox=100.64.0.1 oakbox=100.64.0.2";
        WEB_BIND = ip; MAIL_TO = "ada@example.net"; AUTO_UPDATE = "0";
        BOX_ROLE = if name == "birchbox" then "primary" else "secondary";
      };
    };
    users.users.bob = { isNormalUser = true; uid = 2000; };
    services.smartd.enable = lib.mkForce false;
    nix.settings.substituters = lib.mkForce [ ];
    # the defaults are bigger than these disks; birchbox never cleans up, oakbox always would
    nix.settings.min-free = if name == "birchbox" then 0 else 1024 * 1024 * 1024 * 1024;
    system.extraDependencies = [ pkgs.busybox pkgs.bash ];
  };
  # a build that needs no nixpkgs: what it runs, and a tag that makes each one new
  expr = pkgs.writeText "job.nix" ''
    { tag, run ? "echo built > $out", extra ? { } }:
    # Pick fixtures whose output lock ordering permits birch -> oak. The reverse direction must
    # decline for those same paths, even if both builders think the other host has more room.
    let
      rank = d: host: builtins.hashString "sha256" ((builtins.unsafeDiscardStringContext d.outPath) + ":" + host);
      pick = salt: let d = derivation ({
        inherit salt;
        name = "job-''${tag}"; system = "${pkgs.stdenv.hostPlatform.system}"; src = "x"; inherit tag;
        builder = builtins.storePath "${pkgs.bash}" + "/bin/bash";
        PATH = builtins.storePath "${pkgs.busybox}" + "/bin";
        args = [ "-c" run ];
      } // extra);
      in if extra ? outputHash || rank d "birchbox" < rank d "oakbox" then d else pick (salt + 1);
    in pick 0
  '';
in
pkgs.testers.runNixOSTest {
  name = "treehouse-builders";
  nodes = { birchbox = machine "birchbox" 1; oakbox = machine "oakbox" 4; };
  testScript = ''
    start_all()
    both = [birchbox, oakbox]
    for m in both:
        m.wait_for_unit("treehouse-setup.service", timeout=600)
        m.wait_for_unit("sharedbox-web.service")
        m.wait_for_open_port(22)

    def sync():
        for _ in range(2):
            for m in both:
                m.succeed("/usr/local/sbin/sharedbox-admin fed-sync >&2")

    def build(tag, args="", user="bob"):
        return birchbox.execute(f"su - {user} -c \"nix-build --no-out-link ${expr} --argstr tag {tag} {args}\" 2>&1", timeout=300)

    def quiet():
        """Until oakbox would take a build. Room is counted from the load, which the start of a VM fills for a minute, and a
        machine with a busy disk takes none (sbnixremote.defer_remote_build). Answers are cached for 15 s, so it has to be
        quiet before and after that time: a timer can start something in between."""
        calm = ("awk '{ exit !($1 < 1.5 && $2 < 1.5) }' /proc/loadavg && "
                "grep -q '^some avg10=[0-4][.][0-9]* avg60=[0-4][.]' /proc/pressure/io")
        oakbox.wait_until_succeeds(f"{calm} && sleep 16 && {calm}", timeout=600)

    def built_on(m, tag):
        return m.execute(f"ls /nix/var/log/nix/drvs/*/*job-{tag}.drv*")[0] == 0

    with subtest("fed-sync exchanges the keys"):
        sync()
        for m in both:
            print(m.succeed("cat /var/lib/treehouse/nix/peers.json /var/lib/treehouse/nix/authorized_keys"))
        quiet()
        oakbox.succeed("grep -q 'from=\"100.64.0.1\",restrict ssh-ed25519' /var/lib/treehouse/nix/authorized_keys")

    with subtest("an ordinary account's build runs on the machine with room, and its result comes back"):
        rc, out = build("one")
        print(out)
        assert rc == 0, out
        assert birchbox.succeed("cat " + out.strip().splitlines()[-1]).strip() == "built"
        assert "treehouse-nix@100.64.0.2" in out and "building here" not in out, out

    with subtest("simultaneous requests for one output finish on both machines"):
        cmd = "nix-build --no-out-link ${expr} --argstr tag race --argstr run 'sleep 3; echo built > $out'"
        for m in both:
            m.succeed(f"({cmd} > /tmp/result && touch /tmp/finished) >/tmp/race-log 2>&1 & echo started")
        for m in both:
            m.wait_until_succeeds("test -e /tmp/finished && test -e $(cat /tmp/result)", timeout=90)
        assert birchbox.succeed("cat /tmp/result") == oakbox.succeed("cat /tmp/result")

    with subtest("a failing build fails with its own message, once"):
        rc, out = build("bad", "--argstr run 'echo went wrong; exit 3'")
        assert rc != 0 and "went wrong" in out and "lost" not in out, out

    with subtest("the other machine deletes what nothing needs before its disk fills"):
        old = oakbox.succeed("echo leftover > /tmp/leftover && nix-store --add /tmp/leftover").strip()
        quiet()
        # Nix deletes alongside a build and stops when it ends
        rc, out = build("tidy", "--argstr run 'sleep 20; echo built > \\$out'")
        assert rc == 0 and "treehouse-nix@100.64.0.2" in out, out
        oakbox.fail(f"test -e {old}")

    with subtest("a build with network access stays on the machine it was asked on"):
        rc, out = build("fetch", "--arg extra '{ outputHash = builtins.hashString \\\"sha256\\\" \\\"built\\\\n\\\"; outputHashAlgo = \\\"sha256\\\"; }'")
        assert rc == 0 and "treehouse-nix@" not in out, out

    with subtest("--builders ''' builds here"):
        rc, out = build("here", "--option builders '''")
        assert rc == 0 and "treehouse-nix@" not in out, out

    with subtest("no way onto the other machine for an account"):
        birchbox.fail("su - bob -c 'cat /etc/sharedbox/fed/nix_ed25519'")
        birchbox.fail("su - bob -c 'ssh -o BatchMode=yes -o StrictHostKeyChecking=no treehouse-nix@100.64.0.2 true'")
        rc, out = build("own", "--option builders 'ssh-ng://bob@100.64.0.2 - - 1 1'")
        assert "bob@100.64.0.2" not in out.replace("--option", ""), out
        # even root's key runs only the Nix daemon there
        out = birchbox.execute("echo | timeout 10 ssh -i /etc/sharedbox/fed/nix_ed25519 -o BatchMode=yes -o StrictHostKeyChecking=no treehouse-nix@100.64.0.2 id 2>&1")[1]
        assert "uid=" not in out, out
        # and only from its own machine
        birchbox.succeed("install -m 600 /etc/sharedbox/fed/nix_ed25519 /tmp/k && cp /tmp/k /tmp/shared-k")
        key = birchbox.succeed("cat /tmp/k")
        oakbox.succeed(f"umask 077; cat > /tmp/k <<'K'\n{key}K")
        oakbox.fail("ssh -i /tmp/k -o BatchMode=yes -o StrictHostKeyChecking=no treehouse-nix@100.64.0.2 true </dev/null")

    with subtest("a machine that dies during a build: the build says so, and agents' nix builds it here by itself"):
        birchbox.succeed("su - bob -c \"PATH=/usr/lib/sharedbox/route-bin:\\$PATH nix --extra-experimental-features 'nix-command flakes' "
            "build -L --no-link -f ${expr} --argstr tag long --argstr run 'sleep 40; echo built > \\$out'; echo ended with \\$?\" > /tmp/long 2>&1 & echo started")
        birchbox.wait_until_succeeds("grep -q treehouse-nix@ /tmp/long", timeout=60)
        oakbox.crash()
        birchbox.wait_until_succeeds("grep -q 'run the command again' /tmp/long", timeout=240)
        birchbox.wait_until_succeeds("grep -q 'ended with' /tmp/long", timeout=120)
        print(birchbox.succeed("cat /tmp/long"))
        birchbox.succeed("grep -q 'building it here' /tmp/long && grep -q 'ended with 0' /tmp/long")
        rc, out = build("after")
        assert rc == 0 and "treehouse-nix@" not in out, out
  '';
}
