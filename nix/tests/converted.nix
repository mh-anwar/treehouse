{ self, pkgs, lib, nixpkgs }:
# A machine moved onto NixOS in place, and the old system taken off it (docs/nixos.md 7.2, treehouse-remove-old).
# The disk is laid out as treehouse-convert leaves one: NixOS in the folder /nixos of the old root filesystem, homes
# and treehouse's folders bound out of that filesystem, a separate data disk, the old system's loader next to
# systemd-boot. An "installer" VM makes that disk; the machine then boots from it with real firmware, and loses power
# in the middle of the steps. Every file that belongs to somebody is compared byte for byte.
let
  uuid = {
    root = "6f0c3a8e-2b8d-4c1e-9a57-3d2e1f0b4c5a";
    data = "0b7e3d51-54c2-4f0e-8a44-9d1c6b2f7e10";
    esp = "ABCD-1234";
    boot = "3d5b8a70-9c1f-4f7e-b7a6-5e0c2d9a1b34";
  };
  binds = [ "/home" "/srv" "/etc/sharedbox" "/var/lib/sharedbox" "/opt/sharedbox" "/var/lib/docker" ];

  uefi = {
    espDevice = "/dev/disk/by-uuid/${uuid.esp}";
    promoted = true;
  };
  system = boot: extra: (lib.nixosSystem {
    modules = [
      self.nixosModules.default
      "${nixpkgs}/nixos/modules/testing/test-instrumentation.nix"
      "${nixpkgs}/nixos/modules/profiles/qemu-guest.nix"
      {
        nixpkgs.hostPlatform = pkgs.stdenv.hostPlatform.system;
        system.stateVersion = "26.11";
        networking.hostName = "cedarbox";
        documentation.enable = false;
        environment.systemPackages = [ pkgs.efibootmgr ];
        services.smartd.enable = lib.mkForce false;   # no SMART disks in a VM
        systemd.services.treehouse-tools-first.enable = lib.mkForce false;   # downloads the coding agents: no internet here
        services.treehouse = {
          enable = true;
          owner = "ada";
          ownerPasswordlessSudo = true;
          devbox.enable = false;
          network.enable = true;
          memory.swapSizeGB = 0;
          settings = { WEB_BIND = "127.0.0.1"; AUTO_UPDATE = "0"; };
          dataDisks = [ { mountPoint = "/data"; uuid = uuid.data; fsType = "ext4"; } ];
          recovery = { generations = 3; healthTimeout = "60s"; gateJobTimeout = "4min"; };
          converted = boot // {
            enable = true;
            device = "/dev/disk/by-uuid/${uuid.root}";
            inherit binds;
          };
        };
      }
      extra
    ];
  }).config.system.build.toplevel;

  before = system uefi { services.treehouse.converted.previousLoader = "/EFI/ubuntu/shimx64.efi"; };
  after = system uefi { };
  # starts, but never gets reachable
  bad = system uefi { services.treehouse.recovery.gateway = "10.0.2.250"; };

  # legacy BIOS: /boot is a partition of its own, the root is on LVM, and the GRUB on both disks is the old system's
  bios = { boot = "bios"; bootDevice = "/dev/disk/by-uuid/${uuid.boot}"; };
  own = bios // { ownBootMenu = true; };
  rescue = self.packages.${pkgs.stdenv.hostPlatform.system}.rescue;
  # the real rescue system; nobody signs in, so it restarts after a minute (30 on a real machine)
  quickRescue = { services.treehouse.rescue.image = pkgs.runCommand "rescue-quick" {
    passthru.cmdline = "${rescue.cmdline} console=ttyS0 treehouse.rescue_wait=60"; } "ln -s ${rescue} $out"; };
  biosBefore = system (bios // { previousLinux = { kernel = "/vmlinuz"; initrd = "/initrd.img"; args = "root=/dev/oldvg/root ro"; }; }) quickRescue;
  biosAfter = system own quickRescue;
  biosBad = system own { imports = [ quickRescue ]; services.treehouse.recovery.gateway = "10.0.2.250"; };
  biosConfigText = pkgs.writeText "treehouse.nix" ''
    { lib, ... }:
    {
      services.treehouse.converted = {
        enable = true;
        boot = "bios";  # legacy BIOS
        binds = [ ${lib.concatMapStringsSep " " (b: ''"${b}"'') binds} ];
        previousLinux = {
          kernel = "/vmlinuz";
          args = "root=/dev/oldvg/root ro";
        };
      };
    }
  '';
  # the old system's menu: its GRUB counts boots, then NixOS's entries are sourced (lib/sbrecovery.py, treehouse-convert)
  oldMenu = pkgs.writeText "grub.cfg" ''
    if [ -s $prefix/grubenv ]; then set have_grubenv=true; load_env; fi
    if [ "''${next_entry}" ]; then
      set default="''${next_entry}"; set next_entry=; save_env next_entry; set boot_once=true
    else set default="0"; fi
    set timeout=2
    if [ -z "''${boot_once}" ]; then
      if [ -z "''${th_try}" ]; then set th_try=1
      elif [ "''${th_try}" = 1 ]; then set th_try=2
      elif [ "''${th_try}" = 2 ]; then set th_try=3
      else set th_try=1; fi
      save_env th_try
    fi
    menuentry 'Old Linux' --id old { linux /vmlinuz root=/dev/oldvg/root ro; initrd /initrd.img; }
    if [ -f /nixos/grub/entries.cfg ]; then source /nixos/grub/entries.cfg; fi
  '';

  configText = pkgs.writeText "treehouse.nix" ''
    { lib, ... }:
    {
      services.treehouse.converted = {
        enable = true;
        promoted = true;
        binds = [ ${lib.concatMapStringsSep " " (b: ''"${b}"'') binds} ];
        previousLoader = "/EFI/ubuntu/shimx64.efi";
      };
    }
  '';

  # what the old system left on the filesystem
  oldSystem = pkgs.writeShellScript "old-system" ''
    set -eu
    cd "$1"
    fill() { mkdir -p "$(dirname "$1")"; head -c "$2" /dev/urandom > "$1"; }
    for i in $(seq 60); do fill "usr/lib/pkg$i/lib.so" 70000; fill "nix/store/old$i/bin/x" 50000; done
    fill usr/bin/ls 1000; chmod 4755 usr/bin/ls; ln -s usr/bin bin; ln -s usr/lib lib; ln -s /home usr/to-home
    fill usr/local/bin/mine 500; fill swap.img 9000000; fill boot/vmlinuz-7 900000
    fill etc/passwd 300; fill etc/myapp/conf 300; fill root/notes.txt 300; fill root/.npm/x 40000
    fill var/cache/apt/a.deb 90000; fill var/lib/dpkg/status 9000; fill var/log/syslog 9000
    fill var/lib/containerd/images/layer 90000; fill var/lib/postgresql/18/main/base 90000; ln -s /run var/run
    fill opt/google/chrome 9000; mkdir -p mnt media proc sys dev tmp data
    # people's folders and treehouse's, which NixOS uses too
    for i in $(seq 40); do fill "home/ada/mine/f$i" 30000; fill "home/bob/mine/f$i" 30000; done
    ln -s /etc/passwd home/bob/mine/link
    for d in srv/mine etc/sharedbox/mine var/lib/sharedbox/mine opt/sharedbox/mine var/lib/docker/volumes/db/_data; do
      for i in 1 2 3; do fill "$d/f$i" 20000; done
    done
  '';

  # the test script's own functions; `machine` is the converted machine
  helpers = ''
    def booted():
        return machine.succeed("readlink -f /run/booted-system").strip()

    def boot_id():
        return machine.succeed("cat /proc/sys/kernel/random/boot_id").strip()

    def up():
        machine.connected = False
        machine.wait_for_unit("multi-user.target", timeout=900)

    def back_on(want, old="", timeout=2400):
        """Wait for a boot of `want` that is known good."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                up()
                if boot_id() != old and booted() == want:
                    machine.wait_until_succeeds(f"test $(readlink -f {GOOD}) = $(readlink -f /run/booted-system)", timeout=120)
                    print("up on", booted())
                    return
            except Exception as e:
                print("waiting:", e)
            time.sleep(5)
        raise Exception(f"never came up on {want}")

    def restart(want, timeout=2400):
        old = boot_id()
        machine.succeed("sync; systemd-run --on-active=1 --timer-property=AccuracySec=100ms systemctl reboot")
        time.sleep(3)
        back_on(want, old, timeout)

    def power_cut(cmd, step):
        """Run cmd until it has done `step` changes, then pull the plug and start again."""
        machine.succeed(f"rm -f /tmp/out; systemd-run -E TREEHOUSE_TEST_STOP_AT={step} -E PATH=$PATH sh -c '{cmd} > /tmp/out 2>&1'")
        machine.wait_until_succeeds("grep -q 'stopped at step' /tmp/out", timeout=120)
        machine.crash()
        machine.start(allow_reboot=True)
        up()

    def boot_partition_step():
        """The step of `hold` at which its second file has left the boot partition (after a hold was cut off)."""
        n = machine.succeed("${pkgs.jq}/bin/jq '.items | length' /var/lib/treehouse/remove-old.json").strip()
        return 3 + int(n) + 2      # the journal, two folders, the renames, two files

    MINE = ("cd / && find home/ada/mine home/bob/mine srv/mine etc/sharedbox/mine var/lib/sharedbox/mine opt/sharedbox/mine"
            " var/lib/docker/volumes/db data/mine -printf '%p %y %m %U %s %l %i\\n' | sort;"
            " find home/ada/mine home/bob/mine srv/mine etc/sharedbox/mine var/lib/sharedbox/mine opt/sharedbox/mine"
            " var/lib/docker/volumes/db data/mine -type f -print0 | sort -z | xargs -0 sha256sum")
    # the old system's own files (not NixOS, not the shared folders)
    OLD = ("cd /old-os && find . \\( -path ./nixos -o -path ./home -o -path ./srv -o -path ./etc/sharedbox -o -path ./var/lib/sharedbox"
           " -o -path ./opt/sharedbox -o -path ./var/lib/docker -o -path ./lost+found \\) -prune -o {} | sort")
    TREE = OLD.format("-printf '%p %y %m %s %l %i\\n'") + "; " + OLD.format("-type f -exec sha256sum {} +").replace("{ }", "{}")

    def mine_is_safe():
        assert machine.succeed(MINE) == mine, "somebody's files changed"
        for d in "${lib.concatStringsSep " " binds}".split():
            machine.succeed(f"mountpoint -q {d}")
  '';

  installer = {
    virtualisation = { memorySize = 3072; cores = 4; diskSize = 4096; emptyDiskImages = [ 14336 ]; writableStore = true; };
    system.extraDependencies = [ before after bad ];
    environment.systemPackages = [ pkgs.gptfdisk pkgs.dosfstools pkgs.e2fsprogs pkgs.nixos-install-tools ];
    nix.settings.experimental-features = [ "nix-command" "flakes" ];
  };
in
{
  vm-remove-old = pkgs.testers.runNixOSTest {
    name = "treehouse-remove-old";
    nodes = { inherit installer; };
    testScript = ''
      import os, shutil, time

      BEFORE, AFTER, BAD = "${before}", "${after}", "${bad}"
      GOOD = "/nix/var/nix/profiles/system-profiles/last-good"

      installer.start()
      installer.wait_for_unit("multi-user.target")
      with subtest("a disk as treehouse-convert leaves it"):
          installer.succeed(
              "sgdisk -n1:0:+1500M -t1:EF00 -n3:-500M:0 -t3:8300 -n2:0:0 -t2:8300 /dev/vdb && udevadm settle",
              "mkfs.vfat -F32 -i ${lib.replaceStrings [ "-" ] [ "" ] uuid.esp} /dev/vdb1",
              "mkfs.ext4 -q -U ${uuid.root} /dev/vdb2 && mkfs.ext4 -q -U ${uuid.data} /dev/vdb3",
              "mkdir -p /old /data3 /target && mount /dev/vdb2 /old && mount /dev/vdb3 /data3",
              "${oldSystem} /old",
              "mkdir /data3/mine && head -c 3000000 /dev/urandom > /data3/mine/big",
              "mkdir -p /old/nixos/boot /old/nixos/etc/nixos && mount --bind /old/nixos /target && mount /dev/vdb1 /target/boot",
              "cp ${configText} /target/etc/nixos/treehouse.nix && chmod 644 /target/etc/nixos/treehouse.nix && touch /target/etc/NIXOS",
              "mkdir -p /target/boot/EFI/ubuntu /target/boot/EFI/BOOT",
              "for f in shimx64.efi mmx64.efi; do cp ${pkgs.shim-unsigned}/share/shim/$f /target/boot/EFI/ubuntu/; done",
              "echo 'configfile x' > /target/boot/EFI/ubuntu/grub.cfg",
              "cp ${pkgs.shim-unsigned}/share/shim/shimx64.efi /target/boot/EFI/BOOT/BOOTX64.EFI",
              "cp ${pkgs.shim-unsigned}/share/shim/fbx64.efi /target/boot/EFI/BOOT/",
              "mkdir -p /target/boot/treehouse/fallback-before-nixos && cp /target/boot/EFI/BOOT/* /target/boot/treehouse/fallback-before-nixos/",
          )
          print(installer.succeed("nixos-install --root /target --system ${before} --no-root-passwd --no-channel-copy 2>&1 | tail -20", timeout=1800))
          installer.succeed(f"nix copy --no-check-sigs --to 'local?root=/target' {AFTER} {BAD}", timeout=1800)
          # Nix clears its store by itself on a disk this small: what isn't installed yet has to be held
          installer.succeed(f"ln -s {AFTER} /target/nix/var/nix/gcroots/after && ln -s {BAD} /target/nix/var/nix/gcroots/bad")
          print(installer.succeed("ls -R /target/boot | sed -n 1,60p; df -h /old /target/boot"))
          installer.succeed("umount /target/boot /target /old /data3 && sync")
      disk = os.path.join(str(installer.state_dir), "empty0.qcow2")
      installer.shutdown()

      vars_fd = os.path.join(str(installer.state_dir), "vars.fd")     # what the firmware remembers
      shutil.copy("${pkgs.OVMF.variables}", vars_fd)
      os.chmod(vars_fd, 0o644)
      machine = create_machine(start_command=(
          "${pkgs.qemu_kvm}/bin/qemu-kvm -machine q35 -global ICH9-LPC.noreboot=false -cpu max -smp 2 -m 3072"
          " -drive if=pflash,format=raw,readonly=on,file=${pkgs.OVMF.firmware}"
          f" -drive if=pflash,format=raw,file={vars_fd}"
          f" -drive file={disk},format=qcow2,if=virtio -nic user,model=virtio"), name="cedarbox")

      ${helpers}
      ESP = "cd /boot && find EFI/ubuntu EFI/BOOT treehouse/fallback-before-nixos -type f -exec sha256sum {} + | sort -k2"

      machine.start(allow_reboot=True)
      with subtest("the converted machine runs, with the old system still there"):
          up()
          assert booted() == BEFORE
          machine.wait_until_succeeds(f"test $(readlink -f {GOOD}) = {BEFORE}", timeout=300)
          machine.succeed("systemctl start treehouse-efi-fallback.service")
          disk_dev = "/dev/vda"
          machine.succeed(f"efibootmgr --create-only --disk {disk_dev} --part 1 --label Ubuntu --loader '\\EFI\\ubuntu\\shimx64.efi'")
          order = machine.succeed("efibootmgr | sed -n 's/^BootOrder: //p'").strip()
          ubuntu = machine.succeed("efibootmgr | grep ' Ubuntu' | cut -c5-8").strip()
          machine.succeed(f"efibootmgr --bootorder {order},{ubuntu}")
          print(machine.succeed("efibootmgr -v | grep -v dp:; journalctl -b -u treehouse-efi-fallback -o cat"))
          assert "second copy" in machine.succeed("efibootmgr"), "no second firmware entry"
          mine = machine.succeed(MINE)
          assert len(mine.splitlines()) > 180, mine
          tree, esp = machine.succeed(TREE), machine.succeed(ESP)
          assert "usr/lib/pkg9/lib.so" in tree
          print(machine.succeed("treehouse-remove-old plan"))
          assert machine.succeed(TREE) == tree

      with subtest("nothing moves while the machine still leads to the old system"):
          print(machine.fail("treehouse-remove-old hold"))
          assert machine.succeed(TREE) == tree
          machine.succeed("treehouse-remove-old prepare")
          machine.succeed("! grep -q previousLoader /etc/nixos/treehouse.nix && grep -q promoted /etc/nixos/treehouse.nix")
          machine.succeed(f"treehouse-switch --system {AFTER} --timeout 120", timeout=600)
          machine.fail("test -e /boot/loader/entries/previous-system.conf")

      with subtest("something in use is refused"):
          machine.succeed("mkdir -p /tmp/m && mount --bind /old-os/usr/lib /tmp/m")
          assert "contains usr/lib" in machine.fail("treehouse-remove-old hold")
          machine.succeed("umount /tmp/m")
          # somebody's folder under a name that is on the list: the same folder by its inode
          machine.succeed("mkdir /old-os/snap && mount --bind /home /old-os/snap")
          print(machine.fail("treehouse-remove-old hold"))
          machine.succeed("umount /old-os/snap && rmdir /old-os/snap")
          assert machine.succeed(TREE) == tree
          mine_is_safe()

      with subtest("power cuts while the old system is moved aside, then undone: exactly as before"):
          for step in (1, 4, 20):
              power_cut("treehouse-remove-old hold", step)
              late = boot_partition_step()
              mine_is_safe()
              machine.succeed("treehouse-remove-old undo")
              assert machine.succeed(TREE) == tree, f"undo after step {step} left something different"
              assert machine.succeed(ESP) == esp

      with subtest("a power cut near the end, then the same command goes on"):
          power_cut("treehouse-remove-old hold", late)
          mine_is_safe()
          print(machine.succeed("treehouse-remove-old hold"))
          machine.fail("test -e /old-os/usr || test -e /boot/EFI/ubuntu || test -e /boot/EFI/BOOT/fbx64.efi")
          machine.fail("efibootmgr | grep -q Ubuntu")
          print(machine.fail("treehouse-remove-old delete --yes"))   # not restarted yet
          mine_is_safe()

      with subtest("it restarts without the old system, and undo still works from the holding folder"):
          restart(AFTER)
          print(machine.succeed("treehouse-remove-old check"))
          mine_is_safe()
          power_cut("treehouse-remove-old undo", 20)
          machine.succeed("treehouse-remove-old undo")
          assert machine.succeed(TREE) == tree
          assert machine.succeed(ESP) == esp
          machine.succeed("efibootmgr | grep -q Ubuntu")
          restart(AFTER)
          mine_is_safe()

      with subtest("aside again; a version that never gets reachable still falls back by itself"):
          machine.succeed("treehouse-remove-old hold")
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {BAD} && {BAD}/bin/switch-to-configuration boot")
          restart(AFTER, timeout=3000)
          boots = machine.succeed("journalctl --list-boots | wc -l")
          assert "rebooting" in machine.succeed("journalctl -o cat -u treehouse-trial-reboot -u treehouse-health-gate") or int(boots) > 5
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {AFTER} && {AFTER}/bin/switch-to-configuration boot")
          mine_is_safe()

      with subtest("only through the drive's generic entry (firmware that ignores its boot order): the tries still count"):
          def started_by():
              return machine.succeed("tail -c +5 /sys/firmware/efi/efivars/LoaderImageIdentifier-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f | tr -d '\\0'").strip().lower()

          assert "systemd-boot" in started_by(), started_by()
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {BAD} && {BAD}/bin/switch-to-configuration boot")
          machine.succeed("mv /boot/EFI/systemd/systemd-bootx64.efi /boot/EFI/systemd/gone && sync")
          machine.fail("treehouse-remove-old check")
          machine.crash()
          shutil.copy("${pkgs.OVMF.variables}", vars_fd)     # the firmware knows no entry of ours any more
          os.chmod(vars_fd, 0o644)
          machine.start(allow_reboot=True)
          back_on(AFTER, timeout=3000)
          assert started_by() == "\\efi\\boot\\bootx64.efi", started_by()
          print(machine.succeed("efibootmgr; ls /boot/loader/entries"))
          machine.succeed("ls /boot/loader/entries | grep -q '+0-3'")          # the bad version used up its tries
          machine.succeed("mv /boot/EFI/systemd/gone /boot/EFI/systemd/systemd-bootx64.efi")
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {AFTER} && {AFTER}/bin/switch-to-configuration boot")
          restart(AFTER)
          mine_is_safe()

      with subtest("deleted, with a power cut in the middle"):
          print(machine.succeed("treehouse-remove-old check"))
          print(machine.fail("treehouse-remove-old delete"))   # without --yes
          power_cut("treehouse-remove-old delete --yes", 3)
          mine_is_safe()
          print(machine.succeed("treehouse-remove-old delete --yes"))
          machine.fail("test -e /old-os/treehouse-held")
          print(machine.succeed("ls -A /old-os /old-os/kept-from-old-system /old-os/var /old-os/var/lib /old-os/etc /old-os/opt"))
          for f in ("usr/local/bin/mine", "etc/myapp/conf", "root/notes.txt", "var/lib/containerd/images/layer",
                    "var/lib/postgresql/18/main/base", "var/log/syslog"):
              want = [ln.split()[0] for ln in tree.splitlines() if ln.endswith(f"  ./{f}")]
              assert machine.succeed(f"sha256sum /old-os/kept-from-old-system/{f}").split()[0] == want[0], f
          machine.fail("treehouse-remove-old undo")
          machine.fail("treehouse-convert undo")

      with subtest("the machine without the old system: everything of everybody's and NixOS intact, restarts work"):
          mine_is_safe()
          restart(AFTER)
          mine_is_safe()
          machine.succeed("nix-store --verify --check-contents 2>&1 | tee /dev/stderr | (! grep -i 'modified\\|missing')", timeout=900)
          machine.crash()
          machine.start(allow_reboot=True)
          up()
          mine_is_safe()
          failed = machine.succeed("systemctl --failed --no-legend --plain").strip()
          assert failed == "", failed
          machine.crash()     # the driver waits for a VM that still runs
    '';
  };

  vm-remove-old-bios = pkgs.testers.runNixOSTest {
    name = "treehouse-remove-old-bios";
    nodes.installer = {
      virtualisation = { memorySize = 3072; cores = 4; diskSize = 4096; emptyDiskImages = [ 14336 256 ]; writableStore = true; };
      system.extraDependencies = [ biosBefore biosAfter biosBad ];
      environment.systemPackages = [ pkgs.gptfdisk pkgs.e2fsprogs pkgs.lvm2 pkgs.grub2 pkgs.nixos-install-tools ];
      nix.settings.experimental-features = [ "nix-command" "flakes" ];
    };
    testScript = ''
      import os, time

      BEFORE, AFTER, BAD = "${biosBefore}", "${biosAfter}", "${biosBad}"
      GOOD = "/nix/var/nix/profiles/system-profiles/last-good"

      installer.start()
      installer.wait_for_unit("multi-user.target")
      with subtest("a disk as treehouse-convert leaves it on a legacy-BIOS machine"):
          installer.succeed(
              "sgdisk -n1:2048:+1M -t1:EF02 -n2:0:+1500M -t2:8300 -n4:-500M:0 -t4:8300 -n3:0:0 -t3:8E00 /dev/vdb",
              "sgdisk -n1:2048:+1M -t1:EF02 /dev/vdc && udevadm settle",
              "pvcreate /dev/vdb3 && vgcreate oldvg /dev/vdb3 && lvcreate -y -l 100%FREE -n root oldvg && udevadm settle",
              "mkfs.ext4 -q -U ${uuid.boot} /dev/vdb2 && mkfs.ext4 -q -U ${uuid.root} /dev/oldvg/root && mkfs.ext4 -q -U ${uuid.data} /dev/vdb4",
              "mkdir -p /old /data3 /target && mount /dev/oldvg/root /old && mount /dev/vdb4 /data3",
              "${oldSystem} /old && rm -r /old/boot && mkdir /old/boot",
              "mkdir /data3/mine && head -c 3000000 /dev/urandom > /data3/mine/big",
              "mkdir -p /old/nixos/boot /old/nixos/etc/nixos && mount --bind /old/nixos /target && mount /dev/vdb2 /target/boot",
              "cp ${biosConfigText} /target/etc/nixos/treehouse.nix && chmod 644 /target/etc/nixos/treehouse.nix && touch /target/etc/NIXOS",
              "mkdir -p /target/var/lib/treehouse/boot && touch /target/var/lib/treehouse/boot/promoted",
              # the old system's GRUB on both disks, its kernels and its menu
              "for d in vdb vdc; do grub-install --target=i386-pc --boot-directory=/target/boot --modules='part_gpt ext2 lvm' /dev/$d; done",
              "cp ${oldMenu} /target/boot/grub/grub.cfg && cp ${oldMenu} /target/boot/grub/grub.cfg.before-treehouse-nixos",
              "grub-editenv /target/boot/grub/grubenv create",
              "cd /target/boot && for v in 7 8; do for f in vmlinuz initrd.img System.map config; do head -c 700000 /dev/urandom > $f-$v; done; done;"
              " chmod 600 vmlinuz-* initrd.img-*; ln -s vmlinuz-8 vmlinuz; ln -s initrd.img-8 initrd.img; ln -s vmlinuz-7 vmlinuz.old;"
              " mkdir -m 700 treehouse && head -c 900000 /dev/urandom > treehouse/initrd-generic-8.img",
          )
          print(installer.succeed("nixos-install --root /target --system ${biosBefore} --no-root-passwd --no-channel-copy 2>&1 | tail -20", timeout=1800))
          installer.succeed(f"nix copy --no-check-sigs --to 'local?root=/target' {AFTER} {BAD}", timeout=1800)
          # Nix clears its store by itself on a disk this small: what isn't installed yet has to be held
          installer.succeed(f"ln -s {AFTER} /target/nix/var/nix/gcroots/after && ln -s {BAD} /target/nix/var/nix/gcroots/bad")
          print(installer.succeed("ls -lR /target/boot | grep -v '\\.mod' | sed -n 1,80p; df -h /old /target/boot; cat /target/boot/nixos/grub/entries.cfg"))
          installer.succeed("umount /target/boot /target /old /data3 && vgchange -an oldvg && sync")
      disks = [os.path.join(str(installer.state_dir), f"empty{i}.qcow2") for i in (0, 1)]
      installer.shutdown()

      def cedarbox(order):
          return create_machine(start_command=(
              "${pkgs.qemu_kvm}/bin/qemu-kvm -machine q35 -global ICH9-LPC.noreboot=false -cpu max -smp 2 -m 3072 -nic user,model=virtio"
              + "".join(f" -drive file={disks[i]},format=qcow2,if=none,id=d{i} -device virtio-blk-pci,drive=d{i},serial=disk{i},bootindex={order.index(i)}"
                        for i in (0, 1))), name="cedarbox")

      machine = cedarbox([0, 1])

      ${helpers}
      # the old system's files on the /boot partition (GRUB's environment block and NixOS's own files change by themselves)
      BOOT = ("cd /boot && find . \\( -path ./nixos -o -path ./grub/grub.cfg -o -path ./grub/grubenv -o -path ./lost+found \\) -prune"
              " -o -printf '%p %y %m %l\\n' | sort; find . -path ./nixos -prune -o -type f ! -name grubenv ! -name grub.cfg -exec sha256sum {} + | sort -k2")
      D0, D1 = "/dev/disk/by-id/virtio-disk0", "/dev/disk/by-id/virtio-disk1"
      FIRST = f"for d in {D0} {D1}; do head -c 2097152 $d | sha256sum; done"   # boot sectors and the GRUB behind them

      machine.start(allow_reboot=True)
      with subtest("the converted machine runs, started by the old system's GRUB"):
          up()
          assert booted() == BEFORE
          machine.wait_until_succeeds(f"test $(readlink -f {GOOD}) = {BEFORE}", timeout=300)
          mine = machine.succeed(MINE)
          assert len(mine.splitlines()) > 180, mine
          tree, boot = machine.succeed(TREE), machine.succeed(BOOT)
          first = machine.succeed(FIRST)
          assert "vmlinuz-7" in boot
          print(machine.succeed("treehouse-remove-old plan"))
          assert machine.succeed(TREE) == tree and machine.succeed(BOOT) == boot

      with subtest("nothing moves while the boot menu is the old system's; then the menu is NixOS's own"):
          print(machine.fail("treehouse-remove-old hold"))
          assert machine.succeed(TREE) == tree
          machine.succeed("treehouse-remove-old prepare")
          machine.succeed("! grep -q previousLinux /etc/nixos/treehouse.nix && grep -q 'ownBootMenu = true;' /etc/nixos/treehouse.nix")
          machine.succeed(f"treehouse-switch --system {AFTER} --timeout 120", timeout=600)
          print(machine.succeed("cat /boot/grub/grub.cfg /boot/nixos/grub/entries.cfg"))
          machine.succeed("grep -q 'written by NixOS' /boot/grub/grub.cfg && cmp /boot/grub/grub.cfg.before-treehouse-nixos /boot/grub/grub.cfg.old-system")
          machine.fail("grep -q treehouse-nixos-previous /boot/nixos/grub/entries.cfg")
          restart(AFTER)
          print(machine.succeed("cat /proc/cmdline"))
          assert "treehouse.try=1" in machine.succeed("cat /proc/cmdline"), "the new menu doesn't count boots"
          machine.wait_until_succeeds("! grub-editenv /boot/grub/grubenv list | grep -q th_try", timeout=300)
          boot = machine.succeed(BOOT)
          assert machine.succeed(FIRST) == first, "a boot sector changed"

      with subtest("power cuts while the old system is moved aside, then undone: exactly as before"):
          late = 0
          for step in (1, 20, 0):
              power_cut("treehouse-remove-old hold", step or late)
              late = boot_partition_step()
              mine_is_safe()
              machine.succeed("treehouse-remove-old undo")
              assert machine.succeed(TREE) == tree, f"undo after step {step} left something different"
              assert machine.succeed(BOOT) == boot, f"undo after step {step} left something different on /boot"

      with subtest("aside; it restarts without the old system"):
          print(machine.succeed("treehouse-remove-old hold"))
          machine.fail("ls /boot/vmlinuz* /boot/initrd.img* /boot/treehouse /boot/grub/grub.cfg.old-system 2>/dev/null | grep -q .")
          restart(AFTER)
          print(machine.succeed("treehouse-remove-old check"))
          mine_is_safe()

      with subtest("a version that never gets reachable falls back by itself"):
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {BAD} && {BAD}/bin/switch-to-configuration boot")
          restart(AFTER, timeout=3000)
          assert "treehouse.grub=fallback" in machine.succeed("cat /proc/cmdline")
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {AFTER} && {AFTER}/bin/switch-to-configuration boot")
          mine_is_safe()

      with subtest("a kernel GRUB can't load: the next stage, by itself"):
          machine.succeed("rm /var/lib/treehouse/boot/bad-default")    # or the first try would be the last good one already
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {BAD} && {BAD}/bin/switch-to-configuration boot")
          machine.succeed("sed -i '0,/linux \\/nixos\\/kernels\\//s//linux \\/nixos\\/kernels\\/gone-/' /boot/nixos/grub/entries.cfg && sync && fsfreeze -f /boot && fsfreeze -u /boot")
          restart(AFTER)
          assert "treehouse.try=2" in machine.succeed("cat /proc/cmdline")
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {AFTER} && {AFTER}/bin/switch-to-configuration boot")

      with subtest("two stages failed: the rescue system by itself, then the last good version again"):
          machine.succeed("grub-editenv /boot/grub/grubenv set th_try=2 && sync && fsfreeze -f /boot && fsfreeze -u /boot")
          old = boot_id()
          machine.succeed("systemd-run --on-active=1 systemctl reboot")
          machine.wait_for_console_text("not claimed within 30 minutes", timeout=900)
          time.sleep(20)
          up()
          assert booted() == AFTER and boot_id() != old
          assert "treehouse.try=4" in machine.succeed("cat /proc/cmdline"), "not the stage after the rescue system"
          mine_is_safe()

      def loader():
          return machine.succeed("sed -n 's/.*treehouse.loader=\\([^ ]*\\).*/\\1/p' /proc/cmdline").strip()

      def mbr(disk):
          return machine.succeed(f"head -c 512 {disk} | sha256sum").strip()

      with subtest("NixOS's own GRUB: a broken one costs a power cut, and nothing was written to a boot sector"):
          assert loader() == ""
          print(machine.fail(f"treehouse-grub-disk write {D0}"))
          print(machine.succeed("treehouse-grub-disk build && treehouse-grub-disk status"))
          print(machine.fail(f"treehouse-grub-disk write {D0}"))   # not tried yet
          core = "/boot/nixos/loader/core.img"
          machine.succeed(f"cp {core} /root/core.img && dd if=/dev/zero of={core} bs=1 seek=9000 count=60000 conv=notrunc && treehouse-grub-disk test")
          machine.succeed("fsfreeze -f /boot && fsfreeze -u /boot; systemd-run --on-active=1 systemctl reboot")
          time.sleep(90)
          machine.crash()
          machine.start(allow_reboot=True)
          up()
          assert booted() == AFTER and loader() == ""
          assert machine.succeed(FIRST) == first
          machine.succeed(f"cp /root/core.img {core}")

      def try_loader():
          machine.succeed("treehouse-grub-disk test && fsfreeze -f /boot && fsfreeze -u /boot")
          restart(AFTER)
          print(machine.succeed("cat /proc/cmdline; treehouse-grub-disk status"))
          assert loader() != "", "the new GRUB didn't start this boot"

      with subtest("tried for one boot, then written; a power cut before and after the one sector that switches"):
          try_loader()
          assert machine.succeed(FIRST) == first
          old_mbr = mbr(D0)
          power_cut(f"treehouse-grub-disk write {D0}", 1)
          assert booted() == AFTER and loader() == "" and mbr(D0) == old_mbr
          try_loader()
          power_cut(f"treehouse-grub-disk write {D0}", 2)
          print(machine.succeed("treehouse-grub-disk status"))
          assert booted() == AFTER and loader() != "" and mbr(D0) != old_mbr
          mine_is_safe()

      with subtest("undone: the old GRUB starts it again; then written for good, on both disks"):
          machine.succeed(f"treehouse-grub-disk undo {D0}")
          assert mbr(D0) == old_mbr
          restart(AFTER)
          assert loader() == ""
          try_loader()
          machine.succeed(f"treehouse-grub-disk write {D0}")
          restart(AFTER)
          assert loader() != ""
          machine.succeed(f"treehouse-grub-disk write {D1}")
          print(machine.succeed("treehouse-grub-disk status"))
          restart(AFTER)
          machine.succeed("sfdisk --verify /dev/disk/by-id/virtio-disk0 && sfdisk --verify /dev/disk/by-id/virtio-disk1")

      with subtest("a bad version still falls back with NixOS's GRUB"):
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {BAD} && {BAD}/bin/switch-to-configuration boot")
          restart(AFTER, timeout=3000)
          assert loader() != "" and "treehouse.grub=fallback" in machine.succeed("cat /proc/cmdline")
          machine.succeed(f"nix-env -p /nix/var/nix/profiles/system --set {AFTER} && {AFTER}/bin/switch-to-configuration boot")

      with subtest("the old system deleted, with a power cut in the middle"):
          print(machine.succeed("treehouse-remove-old check"))
          power_cut("treehouse-remove-old delete --yes", 3)
          mine_is_safe()
          print(machine.succeed("treehouse-remove-old delete --yes"))
          machine.fail("test -e /old-os/treehouse-held")
          print(machine.succeed("ls -A /old-os /old-os/kept-from-old-system /boot /boot/grub"))
          restart(AFTER)
          mine_is_safe()
          machine.succeed("nix-store --verify --check-contents 2>&1 | tee /dev/stderr | (! grep -i 'modified\\|missing')", timeout=900)
          failed = machine.succeed("systemctl --failed --no-legend --plain").strip()
          assert failed == "", failed

      with subtest("the BIOS starts the other disk instead"):
          machine.succeed("sync")
          machine.crash()
          machine = cedarbox([1, 0])
          machine.start(allow_reboot=True)
          up()
          assert booted() == AFTER and loader() != ""
          assert "disk1" in machine.succeed("ls -l /dev/disk/by-id/ | grep $(basename $(treehouse-grub-disk status | sed -n 's/^\\(.*\\): .*the BIOS started this disk/\\1/p'))")
          mine_is_safe()

      with subtest("the entries file gone: the menu still starts the rescue system"):
          machine.succeed("rm /boot/nixos/grub/entries.cfg && sync && fsfreeze -f /boot && fsfreeze -u /boot")
          machine.succeed("systemd-run --on-active=1 systemctl reboot")
          machine.wait_for_console_text("treehouse-rescue-deadman-start.*not claimed within", timeout=600)
          machine.crash()
    '';
  };
}
