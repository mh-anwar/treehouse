{ self, pkgs, lib }:
# NixOS VM tests of the add-on (docs/nixos.md section 9), on QEMU q35: it has the same Intel TCO watchdog as
# real machines. Each test is its own set of VMs, so they run in parallel.
#
#  basics       a good version boots and is blessed (and recorded as last good); watchdog armed; firewall;
#               treehouse itself (setup service, dashboard, box, a fixed setting, a friend account made by
#               treehouse keeps uid/linger/subuid/groups across a switch and a reboot, SSH PATH); kernel panic
#               reboots; a frozen PID 1 is reset by the watchdog
#  initrd-ssh   SSH into the initrd while it is held
#  unreachable  a version that can't reach its gateway reboots itself and falls back
#  never-started versions installed one after the other without a restart: after one that fails, the version that really
#               started comes next, not those; "last good" is only ever that one, is repaired when it's wrong and
#               stays in the menu and out of the clean-up
#  missing-disk a version whose initrd waits for a missing disk reboots and falls back
#  hang         a unit hanging before the system is up: deadline, reboot, fallback
#  all-bad      every version bad: the rescue entry boots by itself; fixed from it; back on the good one
#  switch       treehouse-switch: a good change sticks (confirmed from a new SSH connection), a change that cuts
#               SSH from outside is switched back by itself
#  firewall     the firewall check: a good firewall passes; one that drops SSH from Tailscale is switched back, and
#               at boot falls back, though Tailscale's own table names tailscale0; turned off in the configuration
#               it passes, at a switch and at boot
#  rescue-image the real rescue system boots from RAM, takes its keys from the EFI partition, and unclaimed,
#               gives bad versions another try and reboots
#  moved-drive  a drive moved to another PC (empty NVRAM) boots NixOS, not the old system's shim on the removable
#               path; the firmware entry is re-created; the old system stays reachable
#  container-ports  what a container publishes is closed to the home network and open over Tailscale
#  unit-suite   the unit suite (tests/) and the gate test, run by the owner on a real treehouse machine: /etc is
#               NixOS's, programs are not in /usr/bin, and nothing in /etc/systemd may change
let
  keyPair = name: pkgs.runCommand name { nativeBuildInputs = [ pkgs.openssh ]; } ''
    mkdir $out; ssh-keygen -q -t ed25519 -N "" -C ${name} -f $out/id
  '';
  clientKey = keyPair "client-test-key";
  initrdKeyDir = keyPair "initrd-test-hostkey";
  # a plain path string (the option refuses store references); the file is put into each VM's store with
  # system.extraDependencies, so the bootloader installer finds it
  initrdKey = builtins.unsafeDiscardStringContext "${initrdKeyDir}/id";
  clientPub = lib.fileContents "${clientKey}/id.pub";

  # core.nix's /usr/bin (every system program, whatever the caller's PATH). In a VM the envfs module replaces all of
  # fileSystems, so without this the tests ran with NixOS's stock /usr/bin, which has only env and sh.
  treehouseModule = {
    imports = [ self.nixosModules.default ];
    nix.settings.min-free = 0; # the default is bigger than these disks: every build would start with a cleanup
    fileSystems = lib.mkVMOverride {
      "/usr/bin".options = lib.mkOverride 9 [ "bind-mount=/bin" "fallback-path=/run/treehouse-bin" "nofail" ];
    };
  };

  base = { config, pkgs, lib, ... }: {
    imports = [ treehouseModule ];
    virtualisation = {
      useBootLoader = true;
      useEFIBoot = true;
      memorySize = 2048;
      cores = 2;
      qemu.options = [ "-machine" "q35" "-global" "ICH9-LPC.noreboot=false" ];
    };
    system.switch.enable = true;
    system.extraDependencies = [ initrdKeyDir ];
    # what the NixOS installer sets up on a UEFI machine
    boot.loader.systemd-boot.enable = true;
    boot.loader.efi.canTouchEfiVariables = true;
    services.treehouse = {
      enable = true;
      owner = "ada";
      ownerKeys = [ clientPub ];
      ownerPasswordlessSudo = true;
      devbox.enable = false;      # the toolchain is big and not what these tests are about
      memory.swapSizeGB = 0;
      firewall.lanSshFrom = [ "192.168.1.0/24" ];
      settings = { WEB_BIND = "127.0.0.1"; MAIL_TO = "ada@example.net"; AUTO_UPDATE = "0"; };
      recovery = {
        generations = 1;          # the VM's EFI partition is 256 MB (plus last-good and the rescue entry)
        gateway = "192.168.1.3";  # the "lan" node stands in for the home router
        healthTimeout = "90s";
        emergencyTimeout = "60s";
        gateJobTimeout = "4min";
        initrdSsh.hostKey = initrdKey;
      };
    };
    boot.initrd.systemd.network.networks."05-test-vlan" = {
      matchConfig.Name = "eth1";
      address = [ "192.168.1.2/24" ];
    };
    environment.systemPackages = [ pkgs.util-linux pkgs.efibootmgr pkgs.curl ];
    services.smartd.enable = lib.mkForce false; # no SMART disks in a VM (it would fail every switch)
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = "192.168.1.2"; prefixLength = 24; } ];
    networking.interfaces.eth2.ipv4.addresses = lib.mkForce [ { address = "192.168.2.2"; prefixLength = 24; } ];
  };

  # The real rescue system is ~340 MB and the VM's EFI partition is 256 MB: the entry boots a stand-in system
  # here (same entry, same automatic pick); the real image has its own test (rescue-image).
  withRescueStub = nodes: {
    services.treehouse.rescue.image =
      let r = nodes.rescuestub.system.build.toplevel; in
      pkgs.runCommand "rescue-stub" {
        passthru.cmdline = "init=${r}/init ${lib.concatStringsSep " " nodes.rescuestub.boot.kernelParams}";
      } ''
        mkdir $out; ln -s ${r}/kernel $out/bzImage; ln -s ${r}/initrd $out/initrd
      '';
  };

  # the same system under another path: a version of its own that shares its kernel and initrd (the EFI partition has room
  # for three initrds). The name keeps its length, so paths inside programs can be replaced too
  copies = system: map (n: pkgs.runCommand "nixos-system-skipped-test" { inherit n; } ''
    cp -r --no-dereference --preserve=mode ${system} $out; chmod -R u+w $out; echo $n > $out/copy
    grep -rlF ${system} $out | xargs sed -i "s|${system}|$out|g"
  '') [ "1" "2" "3" ];

  mkTest = name: scenarios: trials: pkgs.testers.runNixOSTest {
    name = "treehouse-${name}";
    nodes = lib.filterAttrs (n: _: builtins.elem n ([ "machine" "rescuestub" "lan" "outside" ] ++ trials)) {
      machine = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        system.extraDependencies = map (n: nodes.${n}.system.build.toplevel) (trials ++ [ "rescuestub" ])
          ++ lib.optionals (builtins.elem "neverstarted" scenarios) (copies nodes.skipped.system.build.toplevel);
      };
      # same plus one package (a package-changing switch)
      extrapkg = { nodes, pkgs, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        environment.systemPackages = [ pkgs.hello ];
        environment.etc."treehouse-test-generation".text = "extrapkg";
      };
      # activates fine, but the firewall no longer lets SSH in from the local network
      fwcut = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.firewall.lanSshFrom = lib.mkForce [ "192.0.2.0/24" ];
        environment.etc."treehouse-test-generation".text = "fwcut";
      };
      # Tailscale's traffic is no longer let in (SSH from the local network still is)
      fwdrop = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        networking.firewall.trustedInterfaces = lib.mkForce [ ];
        environment.etc."treehouse-test-generation".text = "fwdrop";
      };
      fwoff = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.firewall.enable = false;
        networking.firewall.enable = false;
        environment.etc."treehouse-test-generation".text = "fwoff";
      };
      unreachable = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.recovery.gateway = lib.mkForce "192.168.1.250"; # on-link, nobody there
        environment.etc."treehouse-test-generation".text = "unreachable";
      };
      # a healthy version whose health gate differs, so a switch to it runs the gate again
      othergate = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.recovery.healthTimeout = lib.mkForce "91s";
        environment.etc."treehouse-test-generation".text = "othergate";
      };
      skipped = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.recovery = { gateway = lib.mkForce "192.168.1.250"; generations = lib.mkForce 4; };
        services.treehouse.recovery.initrdSsh.enable = false;     # no key added to it: every copy has the same initrd
        environment.etc."treehouse-test-generation".text = "skipped";
      };
      missingdisk = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        virtualisation.fileSystems."/srv/gone" = {
          device = "/dev/disk/by-uuid/0000dead-0000-4000-8000-00000000dead";
          fsType = "ext4";
          neededForBoot = true;
        };
        environment.etc."treehouse-test-generation".text = "missingdisk";
      };
      hang = { nodes, pkgs, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        systemd.services.treehouse-test-hang = {
          wantedBy = [ "multi-user.target" ];
          before = [ "multi-user.target" ];
          serviceConfig = { Type = "oneshot"; TimeoutStartSec = "infinity"; ExecStart = "${pkgs.coreutils}/bin/sleep infinity"; };
        };
        environment.etc."treehouse-test-generation".text = "hang";
      };
      heldinitrd = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        boot.initrd.systemd.services.treehouse-test-hold = {
          wantedBy = [ "initrd.target" ];
          before = [ "initrd-root-fs.target" "sysroot.mount" ];
          unitConfig.DefaultDependencies = false;
          serviceConfig = { Type = "oneshot"; ExecStart = "/bin/sleep 180"; TimeoutStartSec = "300"; };
        };
        environment.etc."treehouse-test-generation".text = "heldinitrd";
      };
      rescuestub = { ... }: {
        imports = [ base ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.rescue.enable = false;
        services.treehouse.rescue.image = pkgs.emptyDirectory // { cmdline = ""; };
        services.treehouse.recovery.initrdSsh.enable = false;
        environment.etc."treehouse-test-generation".text = "rescue";
      };
      lan = { ... }: {
        virtualisation.memorySize = 512;
        virtualisation.vlans = [ 1 ];
        networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = "192.168.1.3"; prefixLength = 24; } ];
        networking.firewall.enable = false;
        environment.systemPackages = [ pkgs.openssh pkgs.netcat ];
      };
      outside = { ... }: {
        virtualisation.memorySize = 512;
        virtualisation.vlans = [ 2 ];
        networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = "192.168.2.9"; prefixLength = 24; } ];
        networking.firewall.enable = false;
        environment.systemPackages = [ pkgs.openssh pkgs.netcat ];
      };
    };

    testScript = { nodes, ... }:
      let
        t = n: if nodes ? ${n} then "${nodes.${n}.system.build.toplevel}" else "";
        ssh = "ssh -i /root/id -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=5 -o BatchMode=yes";
      in
      ''
        import select, time
        SCEN = set("${lib.concatStringsSep " " scenarios}".split())
        def want(k):
            return k in SCEN
        good = "${t "machine"}"
        unreachable = "${t "unreachable"}"
        missingdisk = "${t "missingdisk"}"
        heldinitrd = "${t "heldinitrd"}"
        hang = "${t "hang"}"
        othergate = "${t "othergate"}"
        skipped = "${t "skipped"}"
        in_between = "${lib.optionalString (nodes ? skipped) (toString (copies nodes.skipped.system.build.toplevel))}".split()
        extrapkg = "${t "extrapkg"}"
        fwcut = "${t "fwcut"}"
        fwdrop = "${t "fwdrop"}"
        fwoff = "${t "fwoff"}"
        SSH = "${ssh}"

        def current():
            return machine.succeed("readlink -f /run/current-system").strip()

        def gen_label():
            return machine.succeed("cat /etc/treehouse-test-generation 2>/dev/null || echo good").strip()

        def entries():
            out = machine.succeed("ls /boot/loader/entries/").split()
            print("entries:", out)
            return out

        def set_default(system):
            machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {system}")
            machine.succeed(f"{system}/bin/switch-to-configuration boot")
            entries()

        def fire(cmd):
            """Run cmd a second from now in the background, so the driver's command returns first."""
            machine.succeed(f"systemd-run --on-active=1 --timer-property=AccuracySec=100ms /bin/sh -c '{cmd}'")
            time.sleep(3)
            machine.connected = False

        def reboot_by_hand():
            fire("systemctl reboot")

        def wait_new_boot(timeout=1800):
            old = machine.succeed("cat /proc/sys/kernel/random/boot_id").strip()
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    bid = machine.succeed("cat /proc/sys/kernel/random/boot_id", timeout=15).strip()
                    if bid != old:
                        return
                    time.sleep(5)
                except Exception:
                    machine.connected = False
                    try:
                        machine.wait_for_unit("multi-user.target", timeout=900)
                    except Exception as e:
                        print("[wait_new_boot] still booting:", e)
            raise Exception("no reboot within the time limit")

        def started():
            """The versions this machine started, oldest first."""
            lines = machine.succeed("journalctl -q -o cat _TRANSPORT=kernel --grep 'Command line:.*init='")
            out = [x.split("init=")[1].split("/init")[0] for x in lines.splitlines() if "Kernel command line" not in x]
            print("started:", out)
            return out

        def wait_on(system, label, timeout=2400, connected=False):
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    machine.connected = connected
                    connected = False
                    machine.wait_for_unit("multi-user.target", timeout=900)
                    print(f"[{label}] up on:", gen_label(), current())
                    if current() == system:
                        return
                    wait_new_boot()
                except Exception as e:
                    print(f"[{label}] waiting:", e)
            raise Exception(f"[{label}] never came up on the expected version")

        def back_to_good(label, connected=False):
            wait_on(good, label, connected=connected)
            # on trial again, or known to be good: then nothing is counted
            machine.wait_until_succeeds("systemctl -q is-active systemd-bless-boot.service || test ! -e /sys/firmware/efi/efivars/LoaderBootCountPath-*", timeout=300)
            print(machine.succeed("journalctl --list-boots | tail -8"))
            entries()

        for n in ([lan, outside] if want("basics") else [lan]):
            n.start()
            n.wait_for_unit("multi-user.target")
            n.succeed("cp ${clientKey}/id /root/id && chmod 600 /root/id")

        machine.start(allow_reboot=True)

        with subtest("1. a good version boots and is blessed; watchdog armed"):
            machine.wait_for_unit("multi-user.target")
            machine.wait_for_unit("treehouse-health-gate.service")
            machine.wait_for_unit("systemd-bless-boot.service")
            assert current() == good
            print(machine.succeed("journalctl -u treehouse-health-gate -o cat"))
            assert "nixos-zz-rescue.conf" in entries(), "rescue entry missing"
            machine.succeed(f"test \"$(readlink -f /nix/var/nix/profiles/system-profiles/last-good)\" = {good}")
            out = machine.succeed("wdctl 2>&1 || true")
            print(out)
            assert "iTCO" in out, "iTCO watchdog not present"
            machine.succeed("systemctl show -p RuntimeWatchdogUSec | grep -q '1min'")
            # the rescue system's keys are on the EFI partition
            machine.wait_until_succeeds("grep -q client-test-key /boot/treehouse/authorized_keys")
            # ... with a key the owner account added later
            machine.succeed("install -d -m 700 -o ada /home/ada/.ssh && echo 'ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ7pQkZxqk1Vw8yq0l2mG5s3l1cYw2m8b1mZf3kq9xYz added-later' >> /home/ada/.ssh/authorized_keys")
            machine.wait_until_succeeds("grep -q added-later /boot/treehouse/authorized_keys")

        if want("basics"):
          with subtest("2. firewall"):
              lan.wait_until_succeeds("nc -z -w3 192.168.1.2 22")
              lan.succeed(f"{SSH} root@192.168.1.2 true")
              lan.succeed(f"{SSH} ada@192.168.1.2 'sudo -n true'")
              lan.fail("nc -z -w3 192.168.1.2 8090")
              outside.fail("nc -z -w3 192.168.2.2 22")
              lan.fail("ssh -o BatchMode=yes -o PubkeyAuthentication=no -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null root@192.168.1.2 true")

        if want("basics"):
          with subtest("8a. treehouse itself"):
              machine.wait_until_succeeds("test \"$(systemctl show -p ActiveState --value treehouse-setup.service)\" = active", timeout=600)
              print(machine.succeed("journalctl -u treehouse-setup -o cat | tail -40"))
              machine.succeed("systemctl show -p Result treehouse-setup.service | grep -q success")
              machine.succeed("readlink /usr/lib/sharedbox | grep -q '^/nix/store/'")
              machine.succeed("test -x /usr/local/bin/box && test -x /usr/local/sbin/sharedbox-admin")
              machine.wait_for_unit("sharedbox-web.service")
              machine.wait_until_succeeds("curl -fsS -o /dev/null http://127.0.0.1:8090/join || curl -fsS -o /dev/null http://127.0.0.1:8090/", timeout=120)
              print(machine.succeed("su - ada -c 'box status' 2>&1 | head -20"))
              # a setting fixed in the NixOS configuration: in the marked block, and refused at runtime
              machine.succeed("grep -A3 'set by the NixOS configuration' /etc/sharedbox/sharedbox.conf | grep -q '^MAIL_TO=ada@example.net'")
              out = machine.fail("cd /usr/lib/sharedbox && python3 -c 'import sbcommon as s; s.set_config({\"MAIL_TO\": \"x@example.net\"})' 2>&1")
              assert "NixOS configuration" in out, out
              # treehouse's own units: the timers are on
              for u in ["sharedbox-janitor.timer", "sharedbox-tick.timer", "sharedbox-fed.timer", "sharedbox-health-sample.timer"]:
                  machine.succeed(f"systemctl is-active {u}")
              # a wired port as the .link file says, and the queue it got in the initrd (eth1 and eth2 have NixOS's own file)
              print(machine.succeed("tc qdisc show; udevadm info /sys/class/net/eth0 2>&1 | grep LINK_FILE; ethtool -k eth0 | grep gro"))
              machine.succeed("tc qdisc show dev eth0 | grep -qw fq")
              machine.fail("tc qdisc show dev eth0 | grep -q pfifo_fast")
              machine.succeed("ethtool -k eth0 | grep -q 'rx-udp-gro-forwarding: on'")
              # one reused SSH connection per machine in BOXES
              machine.succeed("cd /usr/lib/sharedbox && python3 -c 'import sbcommon as s; s.set_config({\"BOXES\": \"oakbox=100.64.0.3\"})'")
              machine.succeed("/usr/lib/sharedbox/sharedbox-tune apply")
              machine.succeed("su - ada -c 'ssh -G 100.64.0.3' | grep -qi '^serveraliveinterval 15'")
              machine.fail("su - ada -c 'ssh -G 100.64.0.9' | grep -qi '^serveraliveinterval 15'")
              machine.succeed("cd /usr/lib/sharedbox && python3 -c 'import sbcommon as s; s.set_config({\"BOXES\": \"\"})'")
              machine.succeed("/usr/lib/sharedbox/sharedbox-tune apply && test ! -e /etc/ssh/ssh_config.d/60-sharedbox-mux.conf")
              # a switch from a version that had a folder of links: a program that has it mounted keeps it
              machine.succeed("rm /run/treehouse-bin; mkdir -p /run/treehouse-bin /mnt/held; ln -s /bin/sh /run/treehouse-bin/sh")
              machine.succeed("mount --bind /run/treehouse-bin /mnt/held && /run/current-system/activate >&2")
              machine.succeed("test -L /mnt/held/sh && test -L /run/treehouse-bin && test -x /usr/bin/env && umount /mnt/held")
              # the state step again: idempotent
              machine.succeed("systemctl restart treehouse-setup.service")
              # a friend account made by treehouse itself
              machine.succeed("sharedbox-admin add bob --key '${clientPub}'")
              print(machine.succeed("getent passwd bob; id bob; cat /etc/subuid"))
              machine.succeed("getent passwd bob | grep -q ':/run/current-system/sw/bin/bash$'")
              machine.succeed("id -nG bob | grep -qw friends")
              machine.succeed("test -e /var/lib/systemd/linger/bob")
              lan.succeed(f"{SSH} bob@192.168.1.2 'id -u; echo $SHELL'")
              # T3 links mint codes with a NON-interactive `ssh MACHINE "t3 pair ..."`: /usr/local/bin on PATH
              machine.succeed("printf '#!/bin/sh\\necho probe-ok\\n' > /usr/local/bin/treehouse-path-probe && chmod 755 /usr/local/bin/treehouse-path-probe")
              lan.succeed(f"{SSH} bob@192.168.1.2 treehouse-path-probe | grep -q probe-ok")
              lan.succeed(f"{SSH} root@192.168.1.2 treehouse-path-probe | grep -q probe-ok")
              machine.wait_until_fails("systemctl is-active -q user@0.service")
              machine.wait_until_succeeds("grep -q '^bob:' /var/lib/treehouse/subuid.runtime")
              bob_uid = machine.succeed("id -u bob").strip()
              # a package-changing switch: accounts, groups, subuids, linger and the treehouse state stay
              machine.succeed(f"{extrapkg}/bin/switch-to-configuration switch")
              machine.succeed("env -i PATH=/usr/local/bin:/usr/bin:/bin hello")
              # an account's own programs (uv tool install, pipx), on an account without a ~/.profile
              machine.succeed("su - bob -c 'mkdir -p ~/.local/bin && printf \"#!/bin/sh\\n\" > ~/.local/bin/own-tool && chmod 755 ~/.local/bin/own-tool'")
              machine.succeed("su - bob -c 'test ! -e ~/.profile && own-tool'")
              machine.succeed(f"{good}/bin/switch-to-configuration switch")
              machine.succeed(f"test \"$(id -u bob)\" = {bob_uid}")
              machine.succeed("id -nG bob | grep -qw friends")
              machine.succeed("grep -q '^bob:' /etc/subuid && grep -q '^ada:100000:65536' /etc/subuid")
              machine.succeed("test -e /var/lib/systemd/linger/bob")

        if want("basics"):
          with subtest("6. kernel panic reboots by itself"):
              machine.succeed("echo 1 > /proc/sys/kernel/sysrq")
              # the accounts' subordinate ids were saved a moment ago, as after every switch: the crash must not lose them
              machine.succeed("systemctl start treehouse-save-subids.service")
              # writes the filesystem's journal (names, sizes), as any program's fsync does; what's only in memory stays there
              machine.succeed("dd if=/dev/zero of=/var/lib/probe bs=512 count=1 conv=fsync")
              fire("echo c > /proc/sysrq-trigger")
              machine.wait_for_unit("multi-user.target", timeout=600)
              assert current() == good
              machine.succeed("grep -q '^bob:' /var/lib/treehouse/subuid.runtime && grep -q '^bob:' /var/lib/treehouse/subgid.runtime")

        if want("basics"):
          with subtest("8b. treehouse survives a reboot"):
              machine.succeed("getent passwd bob && grep -q '^bob:' /etc/subuid && id -nG bob | grep -qw friends")
              machine.succeed("test -e /var/lib/systemd/linger/bob")
              machine.wait_until_succeeds("systemctl is-active user@$(id -u bob).service")
              machine.wait_for_unit("sharedbox-web.service")
              machine.wait_until_succeeds("test \"$(systemctl show -p ActiveState --value treehouse-setup.service)\" = active", timeout=600)
              lan.succeed(f"{SSH} bob@192.168.1.2 true")

        if want("basics"):
          with subtest("7. the hardware watchdog resets a machine whose PID 1 hangs"):
              t0 = time.time()
              fire("echo 1 > /sys/fs/cgroup/init.scope/cgroup.freeze")
              machine.wait_for_unit("multi-user.target", timeout=900)
              print(f"watchdog reset + boot took {time.time()-t0:.0f}s")
              assert current() == good

        if want("switch"):
          with subtest("11. treehouse-switch: a good change sticks once confirmed from a new connection"):
              lan.wait_until_succeeds(f"{SSH} root@192.168.1.2 true")
              machine.succeed(f"treehouse-switch --system {extrapkg} --confirm --timeout 120 --no-wait")
              lan.wait_until_succeeds(f"{SSH} root@192.168.1.2 'test \"$(cat /etc/treehouse-test-generation)\" = extrapkg && treehouse-switch confirm'", timeout=120)
              machine.wait_until_succeeds("treehouse-switch status | grep -q '\"state\": \"done\"'", timeout=200)
              assert current() == extrapkg
          with subtest("12. treehouse-switch: a change that cuts SSH from outside is switched back by itself"):
              t0 = time.time()
              machine.succeed(f"treehouse-switch --system {fwcut} --confirm --timeout 60 --no-wait")
              machine.wait_until_succeeds("nft list ruleset | grep -q 192.0.2.0/24", timeout=120)
              print(f"switched to the bad version after {time.time()-t0:.0f}s")
              lan.fail(f"{SSH} root@192.168.1.2 true")
              machine.wait_until_succeeds("treehouse-switch status | grep -q '\"state\": \"rolled-back\"'", timeout=300)
              print(f"switched back after {time.time()-t0:.0f}s")
              assert current() == extrapkg, current()
              lan.wait_until_succeeds(f"{SSH} root@192.168.1.2 true", timeout=60)
              print(machine.succeed("treehouse-switch status; cat /var/lib/treehouse/switch/failed.json"))
              # the boot default is the version before as well
              print(machine.succeed("cat /boot/loader/loader.conf"))
              set_default(good)

        if want("firewall"):
          # what tailscaled adds once it is signed in (iptables-nft): its own rule for tailscale0, whatever ours say
          TS = ("nft add table ip filter && nft add chain ip filter ts-input && "
                "nft add rule ip filter ts-input iifname tailscale0 counter accept && nft list ruleset | grep -q tailscale0")
          with subtest("13. a good firewall passes; its table missing does not"):
              machine.succeed(TS)
              print(machine.succeed("treehouse-firewall-check"))
              machine.succeed("nft delete table inet nixos-fw")
              rc, out = machine.execute("treehouse-firewall-check")
              assert rc == 3 and "not loaded" in out, (rc, out)
              machine.succeed("systemctl restart nftables.service && treehouse-firewall-check")
          with subtest("14. treehouse-switch: a firewall turned off in the configuration passes"):
              machine.succeed(f"treehouse-switch --system {fwoff} --timeout 60")
              assert current() == fwoff
              machine.fail("nft list table inet nixos-fw")
              print(machine.succeed("treehouse-firewall-check"))
          with subtest("15. treehouse-switch: a firewall that drops SSH from Tailscale is switched back"):
              machine.succeed(f"treehouse-switch --system {good} --timeout 60")
              machine.fail(f"treehouse-switch --system {fwdrop} --timeout 30 >&2")
              print(machine.succeed("treehouse-switch status"))
              machine.succeed("treehouse-switch status | grep -q 'ssh=no'")
              machine.succeed("nft list ruleset | grep -q ts-input")
              assert current() == good, current()
              machine.succeed("treehouse-firewall-check")
          with subtest("16. at boot: with the firewall turned off the version is blessed"):
              set_default(fwoff)
              reboot_by_hand()
              machine.wait_for_unit("multi-user.target", timeout=600)
              machine.wait_for_unit("systemd-bless-boot.service")
              assert current() == fwoff
          with subtest("17. at boot: a version that drops SSH from Tailscale falls back by itself"):
              set_default(good)      # booted, so it is the last good version again
              reboot_by_hand()
              back_to_good("good")
              set_default(fwdrop)
              reboot_by_hand()
              back_to_good("fwdrop")
              print(machine.succeed("journalctl -u treehouse-health-gate -o cat | grep firewall | sort | uniq -c"))
              machine.succeed("journalctl -u treehouse-health-gate -o cat | grep -q 'drops SSH from Tailscale'")

        if want("initrd"):
          with subtest("3. SSH into the initrd while it is held"):
              set_default(heldinitrd)
              reboot_by_hand()
              lan.wait_until_succeeds(f"{SSH} -p 2222 root@192.168.1.2 test -e /etc/initrd-release", timeout=300)
              print(lan.succeed(f"{SSH} -p 2222 root@192.168.1.2 'cat /etc/initrd-release; systemctl list-jobs --no-legend | head'"))
              machine.wait_for_unit("multi-user.target", timeout=600)
              assert current() == heldinitrd
              set_default(good)
              reboot_by_hand()
              machine.wait_for_unit("multi-user.target", timeout=600)
              assert current() == good

        if want("unreachable"):
          with subtest("4. a version that can't reach the network falls back by itself"):
              set_default(unreachable)
              reboot_by_hand()
              back_to_good("unreachable")

        if want("neverstarted"):
          LAST = "/nix/var/nix/profiles/system-profiles/last-good"
          SYS = "/nix/var/nix/profiles/system"

          def menu():
              """{system: counter} of the NixOS entries."""
              out = {}
              for x in entries():
                  if x.startswith("nixos-") and x != "nixos-zz-rescue.conf":
                      text = machine.succeed(f"cat /boot/loader/entries/{x}")
                      out[text.split("init=")[1].split("/init")[0]] = x[:-5].partition("+")[2]
              return out

          with subtest("4b. a switch to a version that hasn't started doesn't make it the last good one"):
              machine.succeed(f"nix-env -p {SYS} --set {othergate} && {othergate}/bin/switch-to-configuration switch 2>&1 | tail -20")
              machine.wait_until_succeeds("systemctl is-active treehouse-health-gate.service", timeout=120)
              print(machine.succeed("journalctl -b -u treehouse-health-gate -o cat"))
              assert current() == othergate
              assert machine.succeed(f"readlink -f {LAST}").strip() == good

          with subtest("4c. more versions than the menu keeps, a wrong last good one, a clean-up: the started one stays"):
              a, b, newest = in_between
              set_default(good)                       # the one from 4b leaves the menu, or the EFI partition is too small
              machine.succeed(f"nix-env -p {SYS} --delete-generations old")
              for x in (skipped, a, b):
                  set_default(x)
                  print(machine.succeed("df -h /boot | tail -1; ls -s /boot/EFI/nixos"))
              machine.succeed(f"nix-env -p {LAST} --set {b}")               # what an earlier treehouse did
              set_default(newest)
              machine.succeed(f"test $(readlink -f {LAST}) = {good}")
              want_menu = {good: "", skipped: "0-0", a: "0-0", b: "0-0", newest: "3"}
              assert menu() == want_menu, menu()
              machine.succeed(f"nix-env -p {SYS} --delete-generations old && nix-store --gc --print-roots | grep -q 'last-good.*{good}'")
              set_default(a)                                                   # back to a replaced one: it gets its tries
              assert menu() == {good: "", newest: "0-0", a: "3"}, menu()
              for x in (skipped, b, newest):
                  set_default(x)
              assert menu() == want_menu, menu()

          with subtest("4d. the newest one fails its tries: straight back to the one that had started"):
              boots = int(machine.succeed("journalctl --list-boots -q | wc -l"))
              reboot_by_hand()
              back_to_good("never-started")
              assert started()[boots:] == [newest] * 3 + [good], started()[boots:]
              assert menu()[newest] == "0-3"

        if want("missingdisk"):
          with subtest("5. an initrd waiting for a missing disk reboots and falls back"):
              set_default(missingdisk)
              reboot_by_hand()
              back_to_good("missingdisk")
              # the profile still names the version that didn't start: no restart into it every night
              out = machine.succeed("/usr/lib/sharedbox/sharedbox-janitor reboot --if-required")
              assert "didn't start last time" in out, out

        if want("hang"):
          with subtest("9. a unit hanging before the system is up: deadline, reboot, fallback"):
              set_default(hang)
              boots = int(machine.succeed("journalctl --list-boots -q | wc -l"))
              reboot_by_hand()
              # Not a word to the hanging starts: a command sent to one that restarts swallows the greeting of the next
              # start's shell, and the test then waits for it forever. Only the good version gets this far.
              while not machine.last_lines.empty():
                  machine.last_lines.get()
              # (exact: the driver joins the lines, so ".*" would reach into later ones)
              machine.wait_for_console_text("Reached target Multi-User System", timeout=2400)
              time.sleep(5)
              shell = machine.shell
              assert shell is not None
              while select.select([shell], [], [], 3)[0]:      # the greetings of all four starts
                  shell.recv(65536)
              machine.connected = True
              back_to_good("hang", connected=True)
              assert started()[boots:] == [hang] * 3 + [good], started()[boots:]

        if want("allbad"):
          with subtest("10. every version bad: the rescue entry boots by itself; fixed from inside it"):
              set_default(unreachable)
              good_entry = None
              for x in entries():
                  if not x.startswith("nixos-") or x == "nixos-zz-rescue.conf":
                      continue
                  base = x[:-5].split("+")[0]
                  if good in machine.succeed(f"cat /boot/loader/entries/{x}"):
                      good_entry = base
                  machine.succeed(f"mv /boot/loader/entries/{x} /boot/loader/entries/{base}+0-3.conf")
              assert good_entry, "no entry boots the good system"
              entries()
              reboot_by_hand()
              deadline = time.time() + 3000
              while time.time() < deadline:
                  machine.connected = False
                  try:
                      machine.wait_for_unit("multi-user.target", timeout=900)
                      if gen_label() == "rescue":
                          break
                      wait_new_boot()
                  except Exception as e:
                      print("[all-bad] waiting:", e)
              assert gen_label() == "rescue", "the rescue entry was not booted"
              machine.succeed(f"mv /boot/loader/entries/{good_entry}+0-3.conf /boot/loader/entries/{good_entry}.conf")
              reboot_by_hand()
              machine.wait_for_unit("multi-user.target", timeout=900)
              assert current() == good, f"expected the good version after the fix, got {gen_label()}"
      '';
  };

  # The real rescue system, booted straight from its kernel and initrd: an EFI partition holds its keys and three
  # NixOS entries that all used up their tries. Unclaimed (treehouse.rescue_wait=60), it gives them another try
  # and reboots.
  rescue = self.packages.${pkgs.stdenv.hostPlatform.system}.rescue;
  rescueImageTest = pkgs.testers.runNixOSTest {
    name = "treehouse-rescue-image";
    nodes = { };
    testScript = ''
      import subprocess
      img = "/tmp/rescue-disk.img"
      def sh(c):
          print("$", c); subprocess.run(c, shell=True, check=True)
      sh(f"${pkgs.coreutils}/bin/truncate -s 300M {img}")
      sh(f"${pkgs.gptfdisk}/bin/sgdisk -n1:2048:+100M -t1:EF00 -n2:206848:+150M -t2:8300 {img}")
      # the machine's root filesystem, with a Tailscale state file the rescue system copies (read-only)
      sh("mkdir -p /tmp/rootfs/var/lib/tailscale && echo '{\"_profiles\":\"e30=\"}' > /tmp/rootfs/var/lib/tailscale/tailscaled.state")
      sh("${pkgs.e2fsprogs}/bin/mkfs.ext4 -q -d /tmp/rootfs /tmp/root.img 150M")
      sh(f"${pkgs.coreutils}/bin/dd if=/tmp/root.img of={img} bs=512 seek=206848 conv=notrunc status=none")
      sh("${pkgs.coreutils}/bin/dd if=/dev/zero of=/tmp/esp.img bs=1M count=100 status=none")
      sh("${pkgs.dosfstools}/bin/mkfs.vfat -n ESP /tmp/esp.img")
      sh("${pkgs.mtools}/bin/mmd -i /tmp/esp.img ::/treehouse ::/loader ::/loader/entries")
      sh("cp ${clientKey}/id.pub /tmp/authorized_keys && ${pkgs.mtools}/bin/mcopy -i /tmp/esp.img /tmp/authorized_keys ::/treehouse/authorized_keys")
      for g in (3, 4, 5):
          sh(f"printf 'title x\\n' > /tmp/e && ${pkgs.mtools}/bin/mcopy -i /tmp/esp.img /tmp/e ::/loader/entries/nixos-generation-{g}+0-3.conf")
      sh(f"${pkgs.coreutils}/bin/dd if=/tmp/esp.img of={img} bs=1M seek=1 conv=notrunc status=none")
      rescue = create_machine(start_command=(
          "${pkgs.qemu_kvm}/bin/qemu-kvm -machine q35 -m 1536 -nographic -no-reboot"
          " -kernel ${rescue}/bzImage -initrd ${rescue}/initrd"
          " -append '${rescue.cmdline} console=ttyS0 treehouse.rescue_wait=60'"
          f" -drive file={img},format=raw,if=virtio -nic user,model=virtio,hostfwd=tcp:127.0.0.1:2299-:22"
      ), name="rescue")
      rescue.start()
      rescue.wait_for_console_text("keys: 1", timeout=300)
      import time
      SSH = ("${pkgs.openssh}/bin/ssh -p 2299 -i /tmp/id -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
             " -o ConnectTimeout=5 -o BatchMode=yes root@127.0.0.1")
      sh("cp ${clientKey}/id /tmp/id && chmod 600 /tmp/id")
      out = ""
      for i in range(40):
          r = subprocess.run(SSH + " 'hostname; test -s /run/treehouse-ts/tailscaled.state && echo ts-state-copied; systemctl is-active tailscaled; cat /sys/class/watchdog/watchdog0/state; command -v nixos-enter'", shell=True, capture_output=True, text=True)
          if r.returncode == 0:
              out = r.stdout
              break
          time.sleep(2)
      print(out)
      assert "treehouse-rescue" in out, "no SSH into the rescue system with the key from the EFI partition"
      assert "ts-state-copied" in out, "the Tailscale state wasn't copied"
      assert "active" in out.split("ts-state-copied", 1)[1], "the watchdog isn't active"
      assert "bin/nixos-enter" in out, "the steps in a machine's record (lib/sbrecord.py) need nixos-enter"
      rescue.wait_for_console_text("gave the newest versions another try", timeout=300)
      rescue.wait_for_console_text("reboot", timeout=120)
      rescue.wait_for_shutdown()
      sh(f"${pkgs.coreutils}/bin/dd if={img} of=/tmp/esp-after.img bs=1M skip=1 count=100 status=none")
      out = subprocess.run("${pkgs.mtools}/bin/mdir -b -i /tmp/esp-after.img ::/loader/entries", shell=True, capture_output=True, text=True).stdout
      print(out)
      assert out.count("+1-0.conf") == 3, out
      cnt = subprocess.run("${pkgs.mtools}/bin/mtype -i /tmp/esp-after.img ::/treehouse/rescue-resets", shell=True, capture_output=True, text=True).stdout
      assert cnt.strip() == "1", cnt
    '';
  };

  # A drive moved to another PC (docs/nixos.md 3.1): the firmware has no boot entry for it and starts the EFI
  # removable path. The "old system" is a real shim + fbx64.efi chain (what Ubuntu leaves on \EFI\BOOT) whose
  # second stage is a unified kernel image of this same NixOS marked treehouse.test=old-system, so the test can
  # tell where a boot landed. Before the fix that is where an empty NVRAM lands; after it, NixOS.
  movedDriveTest = pkgs.testers.runNixOSTest {
    name = "treehouse-moved-drive";
    nodes = {
      machine = { pkgs, ... }: {
        imports = [ base ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.rescue.enable = false;
        services.treehouse.rescue.image = pkgs.emptyDirectory // { cmdline = ""; };
        # what a machine moved in place has (converted.nix), without the converted root layout
        services.treehouse.converted.previousLoader = "/EFI/ubuntu/shimx64.efi";
        boot.loader.systemd-boot.extraEntries."previous-system.conf" = ''
          title previous system (before NixOS)
          sort-key zzz-previous
          efi /EFI/ubuntu/shimx64.efi
        '';
        environment.systemPackages = [ pkgs.systemdUkify ];
        environment.etc."treehouse-test-shim".source = "${pkgs.shim-unsigned}/share/shim";
      };
      lan = { ... }: {
        virtualisation.memorySize = 512;
        virtualisation.vlans = [ 1 ];
        networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = "192.168.1.3"; prefixLength = 24; } ];
        networking.firewall.enable = false;
      };
    };
    testScript = { nodes, ... }: ''
      import glob, os, shutil, time
      good = "${nodes.machine.system.build.toplevel}"
      shim = "/etc/treehouse-test-shim"
      stub = "${pkgs.systemdUkify}/lib/systemd/boot/efi/linuxx64.efi.stub"
      empty_vars = "${nodes.machine.virtualisation.efi.variables}"
      MARK = "treehouse.test=old-system"
      SDBOOT = "/boot/EFI/systemd/systemd-bootx64.efi"
      FB = "/boot/EFI/BOOT/BOOTX64.EFI"

      def landed():
          machine.wait_for_unit("multi-user.target", timeout=900)
          cmdline = machine.succeed("cat /proc/cmdline")
          where = "old-system" if MARK in cmdline else "nixos"
          print("landed on:", where, "|", machine.succeed("efibootmgr -v").replace("\n", " / ")[:900])
          return where

      def reboot():
          machine.succeed("systemd-run --on-active=1 --timer-property=AccuracySec=100ms systemctl reboot")
          time.sleep(3)
          machine.connected = False

      def wait_new_boot(old):
          deadline = time.time() + 1200
          while time.time() < deadline:
              try:
                  machine.wait_for_unit("multi-user.target", timeout=900)
                  if machine.succeed("cat /proc/sys/kernel/random/boot_id", timeout=15).strip() != old:
                      return
              except Exception as e:
                  print("waiting:", e)
                  machine.connected = False
              time.sleep(5)
          raise Exception("no new boot")

      def boot_id():
          return machine.succeed("cat /proc/sys/kernel/random/boot_id").strip()

      def move_drive(label):
          """Power off, then boot with the firmware variables of a PC that has never seen this drive."""
          machine.shutdown()
          vars_files = glob.glob(os.path.join(str(machine.state_dir), "*efi-vars.fd"))
          assert len(vars_files) == 1, f"firmware variables file not found: {os.listdir(str(machine.state_dir))}"
          os.remove(vars_files[0])
          shutil.copy(empty_vars, vars_files[0])
          os.chmod(vars_files[0], 0o644)
          print(f"[{label}] NVRAM emptied ({vars_files[0]})")
          machine.start(allow_reboot=True)

      def ours():
          return machine.succeed("efibootmgr -v | grep -i 'systemd-bootx64.efi' | cut -c5-8").split()

      def order():
          return machine.succeed("efibootmgr | sed -n 's/^BootOrder: //p'").strip().split(",")

      lan.start()
      machine.start(allow_reboot=True)

      with subtest("0. a blessed NixOS; the guard keeps systemd-boot on the removable path"):
          machine.wait_for_unit("systemd-bless-boot.service")
          assert landed() == "nixos"
          machine.wait_until_succeeds("systemctl show -p Result treehouse-efi-fallback.service | grep -q success")
          print(machine.succeed("journalctl -u treehouse-efi-fallback -o cat"))
          machine.succeed(f"cmp {SDBOOT} {FB}")
          assert ours(), "no firmware entry for systemd-boot"

      with subtest("1. the state of a machine moved in place before this change: Ubuntu's shim on the removable path"):
          entry = machine.succeed(f"grep -l '{good}/init' /boot/loader/entries/nixos-*.conf | head -1").strip()
          linux = machine.succeed(f"sed -n 's/^linux //p' {entry}").strip()
          initrd = machine.succeed(f"sed -n 's/^initrd //p' {entry}").strip()
          opts = machine.succeed(f"sed -n 's/^options //p' {entry}").strip()
          machine.succeed(
              f"ukify build --stub={stub} --linux=/boot{linux} --initrd=/boot{initrd}"
              f" --cmdline='{opts} {MARK} systemd.mask=treehouse-efi-fallback.service' --output=/tmp/old-system.efi")
          csv = "shimx64.efi,ubuntu,,This is the boot entry for ubuntu\n".encode("utf-16")   # with BOM, like Ubuntu's
          with open("/tmp/BOOTX64.CSV", "wb") as f:
              f.write(csv)
          machine.copy_from_host("/tmp/BOOTX64.CSV", "/tmp/BOOTX64.CSV")
          machine.succeed(
              "mkdir -p /boot/EFI/ubuntu"
              " && cp /tmp/old-system.efi /boot/EFI/ubuntu/grubx64.efi"
              f" && cp {shim}/shimx64.efi {shim}/mmx64.efi /tmp/BOOTX64.CSV /boot/EFI/ubuntu/"
              f" && cp {shim}/shimx64.efi {FB} && cp {shim}/fbx64.efi {shim}/mmx64.efi /boot/EFI/BOOT/"
              " && sync -f /boot")
          print(machine.succeed("df -h /boot; ls -la /boot/EFI/BOOT /boot/EFI/ubuntu"))
          ubuntu_before = machine.succeed("cd /boot/EFI/ubuntu && sha256sum *")

      with subtest("2. without the fix: empty NVRAM lands on the old system (shim, fbx64 registers it first)"):
          move_drive("before")
          assert landed() == "old-system", "the bug didn't reproduce: the removable path should have booted the old system"
          out = machine.succeed("efibootmgr -v")
          assert "\\EFI\\ubuntu\\shimx64.efi".lower() in out.lower(), "fbx64.efi didn't register the old system"

      with subtest("3. the fix arrives with a switch: systemd-boot on the removable path, the old loader kept"):
          machine.succeed("/run/current-system/bin/switch-to-configuration boot")
          machine.succeed(f"cmp {SDBOOT} {FB}")
          machine.succeed(f"cmp {shim}/shimx64.efi /boot/treehouse/fallback-before-nixos/BOOTX64.EFI")
          machine.succeed(f"cmp {shim}/fbx64.efi /boot/EFI/BOOT/fbx64.efi")
          assert machine.succeed("cd /boot/EFI/ubuntu && sha256sum *") == ubuntu_before, "the old system's files changed"
          machine.fail("test -e /boot/EFI/BOOT/treehouse-new.efi")

      with subtest("4. with the fix: empty NVRAM boots NixOS, and the firmware entry is created, first"):
          move_drive("after")
          assert landed() == "nixos", "an empty NVRAM didn't boot NixOS"
          assert machine.succeed("readlink -f /run/current-system").strip() == good
          machine.succeed("test -e /sys/firmware/efi/efivars/LoaderEntrySelected-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f")
          machine.wait_until_succeeds("systemctl show -p Result treehouse-efi-fallback.service | grep -q success")
          print(machine.succeed("journalctl -b -u treehouse-efi-fallback -o cat"))
          mine = ours()
          assert len(mine) == 1 and order()[0] == mine[0], f"entry {mine}, order {order()}"
          assert "treehouse NixOS" in machine.succeed("efibootmgr")
          failed = machine.succeed("systemctl --failed --no-legend --plain").strip()
          assert failed == "", f"failed units: {failed}"

      with subtest("5. an entry for the old loader put ahead (what fbx64 does) is moved behind NixOS's"):
          disk = machine.succeed("lsblk -dno PKNAME $(findmnt -no SOURCE /boot)").strip()
          machine.succeed(f"efibootmgr --create --disk /dev/{disk} --part 1 --label ubuntu --loader '\\EFI\\ubuntu\\shimx64.efi'")
          assert order()[0] not in ours()
          machine.succeed("systemctl start treehouse-efi-fallback.service")
          assert order()[0] in ours(), order()
          b = boot_id(); reboot(); wait_new_boot(b)
          assert landed() == "nixos"

      with subtest("6. the old system stays one menu entry away, and the next boot is NixOS again"):
          machine.succeed("bootctl set-oneshot previous-system.conf")
          b = boot_id(); reboot(); wait_new_boot(b)
          assert landed() == "old-system", "the previous-system entry didn't boot the old system"
          b = boot_id(); reboot(); wait_new_boot(b)
          assert landed() == "nixos"

      with subtest("7. a write that fails (EFI partition full) or was cut off leaves a whole loader there"):
          machine.succeed(f"cp {shim}/shimx64.efi {FB} && sync -f /boot")
          machine.succeed("dd if=/dev/zero of=/boot/filler bs=1M 2>/dev/null || true; sync -f /boot")
          out = machine.fail("treehouse-efi-fallback files /boot 2>&1")
          print(out)
          machine.succeed(f"cmp {shim}/shimx64.efi {FB}")
          machine.fail("test -e /boot/EFI/BOOT/treehouse-new.efi")
          machine.succeed("rm /boot/filler")
          # a copy cut off by a power loss before the rename
          machine.succeed(f"head -c 4096 {SDBOOT} > /boot/EFI/BOOT/treehouse-new.efi")
          machine.succeed("treehouse-efi-fallback files /boot")
          machine.succeed(f"cmp {SDBOOT} {FB}")
          machine.fail("test -e /boot/EFI/BOOT/treehouse-new.efi")
          move_drive("final")
          assert landed() == "nixos"
    '';
  };
  # The same tests checks.yml runs on Ubuntu. They must not depend on, or write to, the machine they run on; on NixOS
  # treehouse enables units by writing files, so a test that forgets to fake that shows up only here.
  unitSuiteTest = pkgs.testers.runNixOSTest {
    name = "treehouse-unit-suite";
    nodes.machine = { pkgs, ... }: {
      imports = [ treehouseModule ];
      virtualisation = { memorySize = 3072; cores = 4; };
      # The suite creates thousands of short-lived Git and SQLite fixtures.
      # Keep their sync writes off the emulated system disk, only in this test VM.
      boot.tmp.useTmpfs = true;
      system.switch.enable = true;
      networking.hostName = "birchbox";   # the default, "machine", is a word the bug reports use
      services.treehouse = {
        enable = true;
        owner = "ada";
        devbox.enable = false;
        recovery.enable = false;    # boots without a boot loader: only the running system matters here
        rescue.enable = false;
        memory.swapSizeGB = 0;
        settings = { WEB_BIND = "127.0.0.1"; AUTO_UPDATE = "0"; };
      };
      services.smartd.enable = lib.mkForce false;
      # what the tests otherwise skip for want of a program
      environment.systemPackages = [
        (lib.hiPrio (pkgs.python3.withPackages (p: [ p.pyyaml ])))
        pkgs.git pkgs.openssl pkgs.restic pkgs.acl pkgs.grub2
      ];
    };
    testScript = ''
      machine.wait_for_unit("multi-user.target")
      # its first run writes treehouse's own units
      machine.wait_until_succeeds("test \"$(systemctl show -p ActiveState --value treehouse-setup.service)\" = active", timeout=600)
      machine.succeed("cp -r ${self} /home/ada/src && chmod -R u+w /home/ada/src && chown -R ada /home/ada/src")
      units = "find /etc/systemd/system /etc/systemd/system.attached | sort"
      before = machine.succeed(units)
      run = "su - ada -c 'cd src && {} 2>&1'"
      # 14 to 25 minutes on GitHub's runners; the job itself ends after 40 (checks.yml)
      print(machine.succeed(run.format("python3 -m unittest discover -s tests"), timeout=2000))
      print(machine.succeed(run.format("python3 tests/e2e_gate.py ."), timeout=300))
      after = machine.succeed(units)
      assert after == before, f"a test changed this machine's units: {set(after.split()) ^ set(before.split())}"
    '';
  };
  # What an account can do without the owner or root: servers that outlive the login, and its own Docker.
  # a machine without UEFI crashes: the log of it is there after the restart
  crashLogTest = pkgs.testers.runNixOSTest {
    name = "treehouse-crash-log";
    nodes.machine = {
      imports = [ treehouseModule ];
      virtualisation.memorySize = 2048;
      services.treehouse = {
        enable = true;
        owner = "ada";
        devbox.enable = false;
        rescue.enable = false;
        memory.swapSizeGB = 0;
        recovery = { crashLogInRam = true; initrdSsh.enable = false; };
        settings.AUTO_UPDATE = "0";
      };
      services.smartd.enable = lib.mkForce false;
    };
    testScript = ''
      machine.start(allow_reboot=True)
      machine.wait_for_unit("multi-user.target")
      assert "ramoops" in machine.succeed("cat /sys/module/pstore/parameters/backend")
      machine.succeed("echo 1 > /proc/sys/kernel/sysrq; echo probe-line-before-the-crash > /dev/kmsg; sync")
      machine.execute("(sleep 1; echo c > /proc/sysrq-trigger) >/dev/null 2>&1 &", check_return=False)
      machine.connected = False
      machine.wait_for_unit("multi-user.target")
      print(machine.execute("journalctl -b -k -o cat | grep -iE 'ramoops|pstore'; uptime; ls -lR /var/lib/systemd/pstore /sys/fs/pstore; journalctl -b -u systemd-pstore")[1])
      machine.wait_until_succeeds("grep -rq probe-line-before-the-crash /var/lib/systemd/pstore")
    '';
  };
  # What a container publishes: closed to the home network (vlan 1), open over Tailscale (vlan 2 stands in for it).
  containerPortsTest = pkgs.testers.runNixOSTest {
    name = "treehouse-container-ports";
    nodes.machine = {
      imports = [ treehouseModule ];
      virtualisation = { memorySize = 3072; cores = 4; diskSize = 4096; vlans = [ 1 2 ]; };
      services.treehouse = {
        enable = true;
        owner = "ada";
        devbox.profile = "minimal";
        recovery.enable = false;
        rescue.enable = false;
        memory.swapSizeGB = 0;
        settings = { WEB_BIND = "127.0.0.1"; AUTO_UPDATE = "0"; };
        firewall = { containerPorts = lib.mkDefault false; lanSshFrom = [ "192.168.0.0/16" "2001:db8::/32" ]; };   # as before the table
      };
      networking.firewall.trustedInterfaces = [ "eth2" ];
      services.smartd.enable = lib.mkForce false;
      specialisation.closed.configuration.services.treehouse.firewall.containerPorts = true;
      specialisation.one.configuration.services.treehouse.firewall = { containerPorts = true; lanContainerPorts = [ 8080 8082 ]; };
    };
    nodes.other = { virtualisation.vlans = [ 1 2 ]; networking.firewall.enable = false; environment.systemPackages = [ pkgs.python3 ]; };
    testScript = { nodes, ... }: let
      special = nodes.machine.specialisation;
      image = pkgs.dockerTools.buildImage { name = "hello"; tag = "test"; copyToRoot = [ pkgs.pkgsStatic.busybox (pkgs.writeTextDir "www/echo" "hi\n") ]; };
      # says something every time /tmp/say changes, over one connection
      talk = pkgs.writeText "talk.py" ''
        import os, socket, sys, time
        s = socket.create_connection((sys.argv[1], int(sys.argv[2])), 10)
        for n in range(1, 4):
            while not os.path.exists(f"/tmp/say{n}"):
                time.sleep(0.1)
            s.sendall(b"hi\n")
            s.settimeout(10)
            open(f"/tmp/heard{n}", "wb").write(s.recv(10))
      '';
    in ''
      start_all()
      other.wait_for_unit("multi-user.target")
      machine.wait_for_unit("docker.service")
      machine.wait_until_succeeds("test \"$(systemctl show -p ActiveState --value treehouse-setup.service)\" = active", timeout=600)
      lan4, lan6 = "${nodes.machine.networking.primaryIPAddress}", "${nodes.machine.networking.primaryIPv6Address}"
      ts4 = machine.succeed("ip -4 -br addr show eth2 | grep -oE '192[.]168[.]2[.][0-9]+'").strip()

      machine.succeed("docker load < ${image} && docker network create --ipv6 six")
      web = "hello:test /bin/httpd -f -h /www"     # a few bytes: this is about reaching a port, not about downloads
      machine.succeed(f"docker run -d --name every -p 0.0.0.0:8080:80 -p '[::]:8080:80' {web}")
      machine.succeed(f"docker run -d --name every6 --network six -p 0.0.0.0:8081:80 -p '[::]:8081:80' {web}")
      machine.succeed("docker run -d --name echo -p 0.0.0.0:8082:80 hello:test /bin/nc -lk -p 80 -e /bin/cat")
      machine.succeed("systemd-run --unit=served ${pkgs.python3}/bin/python3 -m http.server 8091 --bind ::")   # like `box serve`
      other.succeed("systemd-run --unit=outside python3 -m http.server 8070 --bind ::")
      # an account's own Docker
      machine.succeed("ssh-keygen -q -t ed25519 -N ''\'\' -f /root/bob && sharedbox-admin add bob --key \"$(cat /root/bob.pub)\"")
      machine.wait_until_succeeds("systemctl is-active user@$(id -u bob).service")
      def as_bob(cmd):
          return machine.succeed(f"su - bob -c 'export XDG_RUNTIME_DIR=/run/user/$(id -u); {cmd}' 2>&1")
      as_bob("dockerd-rootless-setuptool.sh install")
      # --restart: an account's Docker can be killed once in its first seconds. Its service starts it again, and what is tested
      # here is who reaches a port, so the containers have to come back with it
      as_bob("export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock; docker load < ${image}; docker run -d --restart unless-stopped -p 0.0.0.0:8099:80 " + web)
      machine.wait_until_succeeds("curl -fsS -o /dev/null http://127.0.0.1:8099/echo", timeout=180)
      machine.succeed("systemctl --user -M bob@ kill -s KILL docker.service")
      machine.wait_until_succeeds("curl -fsS -o /dev/null http://127.0.0.1:8099/echo", timeout=180)
      # what treehouse itself asks Docker, with the janitor's own code: a running database is found, in both kinds of Docker
      machine.succeed("docker run -d --name some-postgres hello:test /bin/sleep 9999")
      as_bob("export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock; docker run -d --restart unless-stopped --name bobs-postgres hello:test /bin/sleep 9999")
      ask = "import sys; sys.path.insert(0, '/usr/lib/sharedbox'); import sbdbidle as d; print(sorted(d.stacks(d.docker_bin(), sys.argv[1])))"
      for sock, name in (("/var/run/docker.sock", "some-postgres"), ("/run/user/$(id -u bob)/docker.sock", "bobs-postgres")):
          assert name in machine.succeed(f'${pkgs.python3}/bin/python3 -I -c "{ask}" {sock}'), sock

      def reach(node, host, port):
          path = "" if port in (8070, 8091) else "echo"
          return node.execute(f"curl -gfsS -m 10 --connect-timeout 3 -o /dev/null http://{host}:{port}/{path}")[0] == 0

      def same_as_ever():
          for port in (8080, 8081, 8099, 8091):
              assert reach(machine, "127.0.0.1", port), f"this machine: {port}"
              assert reach(other, ts4, port), f"Tailscale: {port}"
          for port in (8091, 8099):     # ordinary programs: never open to the home network
              assert not reach(other, lan4, port) and not reach(other, f"[{lan6}]", port), port
          # out of a container, and to another container's published port
          outside = "${nodes.other.networking.primaryIPAddress}"
          machine.succeed(f"docker exec every /bin/wget -q -T 5 -O /dev/null http://{outside}:8070/")
          machine.succeed(f"docker exec every6 /bin/wget -q -T 5 -O /dev/null http://{lan4}:8080/echo")

      machine.wait_until_succeeds("curl -fsS -o /dev/null http://127.0.0.1:8081/echo")
      with subtest("without the table a published port is open to the home network"):
          assert reach(other, lan4, 8080) and reach(other, lan4, 8081) and reach(other, f"[{lan6}]", 8081)
          same_as_ever()

      other.succeed(f"systemd-run --unit=talk python3 ${talk} {lan4} 8082")
      other.succeed("sleep 1; touch /tmp/say1")
      other.wait_until_succeeds("grep -q hi /tmp/heard1", timeout=20)
      state = "docker inspect -f '{{.State.Pid}} {{.State.StartedAt}}' every every6 echo; systemctl show -p MainPID docker; systemctl --user -M bob@ show -p MainPID docker"
      before = machine.succeed(state)

      with subtest("a switch closes it, IPv4 and IPv6; nothing restarts and an open connection goes on"):
          print(machine.succeed("${special.closed.configuration.system.build.toplevel}/bin/switch-to-configuration test 2>&1"))
          print(machine.succeed("nft list table inet treehouse-containers"))
          for host in (lan4, f"[{lan6}]"):
              for port in (8080, 8081):
                  assert not reach(other, host, port), (host, port)
          same_as_ever()
          assert before == machine.succeed(state)
          other.succeed("touch /tmp/say2")
          other.wait_until_succeeds("grep -q hi /tmp/heard2", timeout=20)

      with subtest("a port opened on purpose"):
          machine.succeed("${special.one.configuration.system.build.toplevel}/bin/switch-to-configuration test 2>&1")
          assert reach(other, lan4, 8080) and reach(other, f"[{lan6}]", 8080)
          assert not reach(other, lan4, 8081) and not reach(other, f"[{lan6}]", 8081)
          same_as_ever()
          assert before == machine.succeed(state)
          other.succeed("touch /tmp/say3")
          other.wait_until_succeeds("grep -q hi /tmp/heard3", timeout=20)

      with subtest("a container started and Docker restarted afterwards are closed too"):
          machine.succeed("systemctl restart docker && docker start every6")
          machine.wait_until_succeeds("curl -fsS -o /dev/null http://127.0.0.1:8081/echo")
          assert not reach(other, lan4, 8081) and not reach(other, f"[{lan6}]", 8081) and reach(other, ts4, 8081)
    '';
  };
  accountsTest = pkgs.testers.runNixOSTest {
    name = "treehouse-accounts";
    nodes.machine = {
      imports = [ treehouseModule ];
      virtualisation = { memorySize = 3072; cores = 4; diskSize = 4096; };
      services.treehouse = {
        enable = true;
        owner = "ada";
        devbox.profile = "minimal";
        recovery.enable = false;    # boots without a boot loader: only the running system matters here
        rescue.enable = false;
        memory.swapSizeGB = 0;
        settings = { WEB_BIND = "127.0.0.1"; AUTO_UPDATE = "0"; };
      };
      services.smartd.enable = lib.mkForce false;
      networking.firewall.trustedInterfaces = [ "eth1" ];     # stands in for Tailscale
      # one that would restart them, as every changed unit did before
      specialisation.dockerRestarts.configuration.systemd = {
        services.docker = { environment.CHANGED = "yes"; restartIfChanged = lib.mkForce true; };
        user.services.docker = { environment.CHANGED = "yes"; restartIfChanged = lib.mkForce true; };
      };
      # another version of both Dockers' units
      specialisation.docker.configuration.systemd = {
        services.docker.environment.CHANGED = "yes";
        user.services.docker.environment.CHANGED = "yes";
      };
    };
    nodes.other = { };
    testScript = { nodes, ... }: let
      dockerChanged = nodes.machine.specialisation.docker.configuration.system.build.toplevel;
      dockerRestarts = nodes.machine.specialisation.dockerRestarts.configuration.system.build.toplevel;
      image = pkgs.dockerTools.buildImage {
        name = "hello"; tag = "test";
        copyToRoot = [ pkgs.pkgsStatic.busybox ];
      };
    in ''
      def as_bob(cmd):
          return machine.succeed(f"su - bob -c 'export XDG_RUNTIME_DIR=/run/user/$(id -u); {cmd}' 2>&1")

      machine.wait_for_unit("multi-user.target")

      with subtest("the owner account's servers run without a login"):
          machine.wait_until_succeeds("test -e /var/lib/systemd/linger/ada")
          machine.wait_until_succeeds("systemctl is-active user@$(id -u ada).service")

      with subtest("nobody's program can take a port others sign in through, and a number is never given out twice"):
          machine.wait_until_succeeds("test \"$(systemctl show -p ActiveState --value treehouse-setup.service)\" = active", timeout=600)
          machine.succeed("ssh-keygen -q -t ed25519 -N ''\'\' -f /root/bob && sharedbox-admin add bob --key \"$(cat /root/bob.pub)\"")
          machine.wait_until_succeeds("systemctl is-active user@$(id -u bob).service")
          key = "$(cat /root/bob.pub)"
          bind = "${pkgs.python3}/bin/python3 -c 'import socket,sys; socket.socket(socket.AF_INET6 if sys.argv[1]==\"6\" else socket.AF_INET).bind((\"::\" if sys.argv[1]==\"6\" else \"127.0.0.1\", int(sys.argv[2])))'"

          def may(who, port, family=4):
              return machine.execute(f"systemd-run --quiet --wait --pipe --collect --machine={who}@ --user {bind} {family} {port} 2>&1")[0] == 0
          # the website, its front door, the owner T3 (awake and asleep); then what bob may use
          machine.succeed("systemctl stop sharedbox-web.service")
          for port in (8090, 8091, 3773, 3774):
              assert not may("bob", port) and not may("bob", port, 6), port
          machine.succeed("systemctl start sharedbox-web.service")
          for port in (20001, 20099, 5173, 8080):
              assert may("bob", port), port
          machine.succeed(f"sharedbox-admin add carol --key \"{key}\"")   # while bob's programs run
          machine.wait_until_succeeds("systemctl is-active user@$(id -u carol).service")
          assert machine.succeed("id -u carol").strip() == "2001"
          assert not may("bob", 20100) and not may("bob", 20199) and may("bob", 20101)     # only her T3's two
          assert not may("carol", 20099) and may("carol", 20199)
          machine.succeed("sharedbox-admin remove carol")
          machine.fail("id carol")
          machine.succeed(f"sharedbox-admin add dave --key \"{key}\"")
          assert machine.succeed("id -u dave").strip() == "2002"

      with subtest("a friend sets up their own Docker, and it is back after a restart"):
          machine.fail("su - bob -c 'test -w /run/docker.sock'")
          print(as_bob("dockerd-rootless-setuptool.sh install"))
          host = "export DOCKER_HOST=unix://$XDG_RUNTIME_DIR/docker.sock; "
          assert "rootless" in as_bob(host + "docker info")
          as_bob(host + "docker load < ${image}")
          assert "from a container" in as_bob(host + "docker run --rm hello:test /bin/echo from a container")
          assert "/nix/store" not in as_bob("grep ExecStart ~/.config/systemd/user/docker.service")
          # what it publishes arrives whole on another machine, every time (busybox itself, 1.4 MB)
          as_bob(host + "docker run -d -p 0.0.0.0:8095:80 hello:test /bin/httpd -f -h /bin")
          machine.wait_until_succeeds("curl -fsS -o /dev/null http://127.0.0.1:8095/echo", timeout=60)
          address = "${nodes.machine.networking.primaryIPAddress}"
          other.wait_for_unit("multi-user.target")
          other.wait_until_succeeds(f"curl -sS -m 5 -o /dev/null http://{address}:8095/nothing-here", timeout=60)
          print(other.succeed(f"for i in $(seq 40); do curl -sS --connect-timeout 3 -m 6 -o /dev/null -w '%{{size_download}} %{{time_total}}, ' http://{address}:8095/echo || exit 1; done"))
          # all of bob's containers in one group with a limit
          as_bob(host + "docker run -d --name limited hello:test /bin/sleep 9999")
          bobs = "/sys/fs/cgroup/user.slice/user-$(id -u bob).slice/user@$(id -u bob).service/containers.slice"
          machine.succeed(f"ls -d {bobs}/docker-*.scope && test \"$(cat {bobs}/memory.max)\" -lt 3221225472")

      with subtest("system Docker: one limit for all containers; a switch never stops one"):
          machine.succeed("docker load < ${image} && docker run -d --name db --restart unless-stopped hello:test /bin/sleep 9999")
          machine.succeed("ls -d /sys/fs/cgroup/containers.slice/docker-*.scope")
          machine.succeed("/usr/lib/sharedbox/sharedbox-tune apply | grep '^containers: at most'")
          machine.succeed("test \"$(cat /sys/fs/cgroup/containers.slice/memory.max)\" -lt 3221225472")
          pids = "docker inspect -f '{{.State.Pid}}' db"
          before = (machine.succeed(pids), as_bob(host + "docker inspect -f {{.State.Pid}} limited"))
          units = machine.succeed("systemctl show -p MainPID docker; systemctl --user -M bob@ show -p MainPID docker")
          # nobody watches an automatic switch: it refuses to stop containers
          rc, out = machine.execute("treehouse-switch --system ${dockerRestarts} --automatic 2>&1")
          print(out)
          assert rc == 3 and "docker.service" in out and "accounts' own Docker" in out, (rc, out)
          print(machine.execute("${dockerRestarts}/bin/switch-to-configuration dry-activate 2>&1")[1])
          assert before == (machine.succeed(pids), as_bob(host + "docker inspect -f {{.State.Pid}} limited"))
          print(machine.succeed("${dockerChanged}/bin/switch-to-configuration test 2>&1"))
          machine.succeed("systemctl cat docker.service | grep -q CHANGED=yes")
          assert units == machine.succeed("systemctl show -p MainPID docker; systemctl --user -M bob@ show -p MainPID docker")
          assert before == (machine.succeed(pids), as_bob(host + "docker inspect -f {{.State.Pid}} limited"))

      with subtest("bob's Docker, continued"):
          as_bob(host + "docker run -d --name web -p 8099:80 hello:test /bin/httpd -f -h /bin")
          machine.wait_until_succeeds("curl -fsS -o /dev/null http://127.0.0.1:8099/echo")
          machine.shutdown()
          machine.wait_for_unit("multi-user.target")
          machine.wait_until_succeeds("systemctl is-active user@$(id -u bob).service")
          machine.wait_until_succeeds("systemctl --user -M bob@ is-active docker.service")
          assert "from a container" in as_bob(host + "docker run --rm hello:test /bin/echo from a container")
    '';
  };
in
{
  vm-basics = mkTest "basics" [ "basics" ] [ "extrapkg" ];
  vm-switch = mkTest "switch" [ "switch" ] [ "extrapkg" "fwcut" ];
  vm-firewall = mkTest "firewall" [ "firewall" ] [ "fwdrop" "fwoff" ];
  vm-initrd-ssh = mkTest "initrd-ssh" [ "initrd" ] [ "heldinitrd" ];
  vm-unreachable = mkTest "unreachable" [ "unreachable" ] [ "unreachable" ];
  vm-never-started = mkTest "never-started" [ "neverstarted" ] [ "othergate" "skipped" ];
  vm-missing-disk = mkTest "missing-disk" [ "missingdisk" ] [ "missingdisk" ];
  vm-hang = mkTest "hang" [ "hang" ] [ "hang" ];
  vm-all-bad = mkTest "all-bad" [ "allbad" ] [ "unreachable" ];
  vm-rescue-image = rescueImageTest;
  vm-moved-drive = movedDriveTest;
  vm-unit-suite = unitSuiteTest;
  vm-accounts = accountsTest;
  vm-container-ports = containerPortsTest;
  vm-crash-log = crashLogTest;
}
