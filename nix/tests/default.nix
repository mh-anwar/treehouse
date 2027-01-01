{ self, pkgs, lib, nixpkgs }:
# `nix flake check`: an evaluation of a typical machine, and the VM tests (docs/nixos.md section 9).
let
  sample = lib.nixosSystem {
    modules = [
      self.nixosModules.default
      ({ ... }: {
        nixpkgs.hostPlatform = "x86_64-linux";
        system.stateVersion = "26.11";
        networking.hostName = "birchbox";
        fileSystems."/" = { device = "/dev/disk/by-label/nixos"; fsType = "ext4"; };
        fileSystems."/boot" = { device = "/dev/disk/by-label/ESP"; fsType = "vfat"; };
        boot.loader.systemd-boot.enable = true;
        services.treehouse = {
          enable = true;
          owner = "ada";
          ownerKeys = [ "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIExampleExampleExampleExampleExampleExample ada@laptop" ];
          network.enable = true;
          network.wifi = true;
          settings.MAIL_TO = "ada@example.net";
          dataDisks = [ { mountPoint = "/data"; uuid = "1111-2222"; } ];
        };
        # one drive a person has to unlock at every start, one with its key in a file
        boot.initrd.luks.devices.vault = { device = "/dev/disk/by-uuid/3333"; };
        boot.initrd.luks.devices.films = { device = "/dev/disk/by-uuid/4444"; keyFile = "/dev/disk/by-id/key"; };
      })
    ];
  };
  # a legacy-BIOS Ubuntu machine with root on LVM, moved in place (treehouse-convert, docs/nixos.md 7.1)
  convertedBios = lib.nixosSystem {
    modules = [
      self.nixosModules.default
      ({ ... }: {
        nixpkgs.hostPlatform = "x86_64-linux";
        system.stateVersion = "26.11";
        networking.hostName = "aspenbox";
        services.treehouse = {
          enable = true;
          owner = "ada";
          ownerUid = 1002;
          ownerSubIdStart = 231072;
          ownerPasswordlessSudo = true;
          network.enable = true;
          recovery.generations = 4;
          converted = {
            enable = true;
            boot = "bios";
            device = "/dev/disk/by-uuid/eaa91843-0a7f-4994-bcd1-08ce299ff98e";
            bootDevice = "/dev/disk/by-uuid/e381caf9-db2f-4dd3-a2fa-2931ae693fa2";
            binds = [ "/home" "/srv" "/etc/sharedbox" "/var/lib/sharedbox" "/opt/sharedbox" ];
            previousLinux = { kernel = "/vmlinuz"; initrd = "/initrd.img"; args = "root=/dev/mapper/ubuntu--vg-ubuntu--lv ro panic=10"; };
          };
        };
      })
    ];
  };
  # a UEFI Ubuntu machine moved in place and promoted: systemd-boot also on the EFI removable path, the firmware
  # entry kept (efi-fallback.nix)
  convertedUefi = lib.nixosSystem {
    modules = [
      self.nixosModules.default
      ({ ... }: {
        nixpkgs.hostPlatform = "x86_64-linux";
        system.stateVersion = "26.11";
        networking.hostName = "cedarbox";
        services.treehouse = {
          enable = true;
          owner = "ada";
          ownerPasswordlessSudo = true;
          network.enable = true;
          converted = {
            enable = true;
            device = "/dev/disk/by-uuid/6f0c3a8e-2b8d-4c1e-9a57-3d2e1f0b4c5a";
            espDevice = "/dev/disk/by-uuid/ABCD-1234";
            promoted = true;
            previousLoader = "/EFI/ubuntu/shimx64.efi";
          };
        };
      })
    ];
  };
  vm = import ./vm.nix { inherit self pkgs lib; };
in
{
  successor = import ./successor.nix { inherit self pkgs lib; };
  # a switch must not restart the network: every machine that is reached over it has agents working on it
  eval-sample = assert !sample.config.systemd.services.systemd-networkd.restartIfChanged;
    # what the hourly check is told about the configuration (lib/sbwarn.py); a machine that never sleeps
    assert builtins.fromJSON sample.config.environment.etc."treehouse/machine.json".text == {
      asksAtStart = [ { name = "vault"; device = "/dev/disk/by-uuid/3333"; } ];
      dataDisks = [ { mountPoint = "/data"; uuid = "1111-2222"; } ]; drives = [ "/data" ];
      earlySsh = 2222; rescue = true;
    };
    assert !sample.config.systemd.targets.sleep.enable && sample.config.services.logind.settings.Login.HandleLidSwitch == "ignore";
    # what the checks of update steps read: a choice of the configuration, one it never made, and no value for a list
    assert let o = builtins.fromJSON sample.config.environment.etc."treehouse/options.json".text; in
      o."network.wifi" == { set = true; value = true; } && o."backupMirror" == { set = false; value = null; }
      && o.ownerKeys == { set = true; };
    sample.config.system.build.toplevel;
  eval-converted-bios = convertedBios.config.system.build.toplevel;
  eval-converted-uefi = assert convertedUefi.config.systemd.services ? treehouse-efi-fallback;
    # the old system's setuid programs, and only them: a mount option would also reach the folders bound from it
    assert lib.hasSuffix "nosuid,noatime /old-os" convertedUefi.config.systemd.services.treehouse-old-system-nosuid.serviceConfig.ExecStart;
    assert !(lib.elem "nosuid" convertedUefi.config.fileSystems."/old-os".options);
    convertedUefi.config.system.build.toplevel;
  vm-builders = import ./builders.nix { inherit self pkgs lib; };
  vm-backup = import ./backup.nix { inherit self pkgs lib; };
  vm-emergency = import ./emergency.nix { inherit self pkgs lib; };
  vm-first-start = import ./first-start.nix { inherit self pkgs lib; };
  vm-joining = import ./joining.nix { inherit self pkgs lib; };
  vm-installer-join = import ./joining.nix { inherit self pkgs lib; installer = true; };
  vm-standby = import ./standby.nix { inherit self pkgs lib; };
  vm-workspaces = import ./workspaces.nix { inherit self pkgs lib; };
  vm-full-disk = import ./full-disk.nix { inherit self pkgs lib; };
  vm-drives = import ./drives.nix { inherit self pkgs lib; };
  vm-screen = import ./screen.nix { inherit self pkgs lib; };
} // vm // import ./browsers.nix { inherit self pkgs lib; } // import ./converted.nix { inherit self pkgs lib nixpkgs; }
