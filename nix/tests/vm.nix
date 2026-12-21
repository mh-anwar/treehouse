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
#  missing-disk a version whose initrd waits for a missing disk reboots and falls back
#  hang         a unit hanging before the system is up: deadline, reboot, fallback
#  all-bad      every version bad: the rescue entry boots by itself; fixed from it; back on the good one
#  switch       treehouse-switch: a good change sticks (confirmed from a new SSH connection), a change that cuts
#               SSH from outside is switched back by itself
#  rescue-image the real rescue system boots from RAM, takes its keys from the EFI partition, and unclaimed,
#               gives bad versions another try and reboots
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

  base = { config, pkgs, lib, ... }: {
    imports = [ self.nixosModules.default ];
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

  mkTest = name: scenarios: trials: pkgs.testers.runNixOSTest {
    name = "treehouse-${name}";
    nodes = lib.filterAttrs (n: _: builtins.elem n ([ "machine" "rescuestub" "lan" "outside" ] ++ trials)) {
      machine = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        system.extraDependencies = map (n: nodes.${n}.system.build.toplevel) (trials ++ [ "rescuestub" ]);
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
      unreachable = { nodes, ... }: {
        imports = [ base (withRescueStub nodes) ];
        virtualisation.vlans = [ 1 2 ];
        services.treehouse.recovery.gateway = lib.mkForce "192.168.1.250"; # on-link, nobody there
        environment.etc."treehouse-test-generation".text = "unreachable";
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
        import time
        SCEN = set("${lib.concatStringsSep " " scenarios}".split())
        def want(k):
            return k in SCEN
        good = "${t "machine"}"
        unreachable = "${t "unreachable"}"
        missingdisk = "${t "missingdisk"}"
        heldinitrd = "${t "heldinitrd"}"
        hang = "${t "hang"}"
        extrapkg = "${t "extrapkg"}"
        fwcut = "${t "fwcut"}"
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

        def wait_on(system, label, timeout=2400):
            deadline = time.time() + timeout
            while time.time() < deadline:
                try:
                    machine.connected = False
                    machine.wait_for_unit("multi-user.target", timeout=900)
                    print(f"[{label}] up on:", gen_label(), current())
                    if current() == system:
                        return
                    wait_new_boot()
                except Exception as e:
                    print(f"[{label}] waiting:", e)
            raise Exception(f"[{label}] never came up on the expected version")

        def back_to_good(label):
            wait_on(good, label)
            machine.wait_for_unit("systemd-bless-boot.service")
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
              machine.succeed(f"{good}/bin/switch-to-configuration switch")
              machine.succeed(f"test \"$(id -u bob)\" = {bob_uid}")
              machine.succeed("id -nG bob | grep -qw friends")
              machine.succeed("grep -q '^bob:' /etc/subuid && grep -q '^ada:100000:65536' /etc/subuid")
              machine.succeed("test -e /var/lib/systemd/linger/bob")

        if want("basics"):
          with subtest("6. kernel panic reboots by itself"):
              machine.succeed("echo 1 > /proc/sys/kernel/sysrq")
              fire("echo c > /proc/sysrq-trigger")
              machine.wait_for_unit("multi-user.target", timeout=600)
              assert current() == good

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
              machine.wait_until_succeeds("test \"$(cat /etc/treehouse-test-generation)\" = fwcut", timeout=120)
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

        if want("missingdisk"):
          with subtest("5. an initrd waiting for a missing disk reboots and falls back"):
              set_default(missingdisk)
              reboot_by_hand()
              back_to_good("missingdisk")

        if want("hang"):
          with subtest("9. a unit hanging before the system is up: deadline, reboot, fallback"):
              set_default(hang)
              reboot_by_hand()
              wait_on(good, "hang", timeout=3000)
              machine.wait_for_unit("systemd-bless-boot.service")
              entries()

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
          r = subprocess.run(SSH + " 'hostname; test -s /run/treehouse-ts/tailscaled.state && echo ts-state-copied; systemctl is-active tailscaled; cat /sys/class/watchdog/watchdog0/state'", shell=True, capture_output=True, text=True)
          if r.returncode == 0:
              out = r.stdout
              break
          time.sleep(2)
      print(out)
      assert "treehouse-rescue" in out, "no SSH into the rescue system with the key from the EFI partition"
      assert "ts-state-copied" in out, "the Tailscale state wasn't copied"
      assert "active" in out.split("ts-state-copied", 1)[1], "the watchdog isn't active"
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
in
{
  vm-basics = mkTest "basics" [ "basics" ] [ "extrapkg" ];
  vm-switch = mkTest "switch" [ "switch" ] [ "extrapkg" "fwcut" ];
  vm-initrd-ssh = mkTest "initrd-ssh" [ "initrd" ] [ "heldinitrd" ];
  vm-unreachable = mkTest "unreachable" [ "unreachable" ] [ "unreachable" ];
  vm-missing-disk = mkTest "missing-disk" [ "missingdisk" ] [ "missingdisk" ];
  vm-hang = mkTest "hang" [ "hang" ] [ "hang" ];
  vm-all-bad = mkTest "all-bad" [ "allbad" ] [ "unreachable" ];
  vm-rescue-image = rescueImageTest;
}
