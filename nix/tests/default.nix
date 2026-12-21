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
        };
      })
    ];
  };
  vm = import ./vm.nix { inherit self pkgs lib; };
in
{
  eval-sample = sample.config.system.build.toplevel;
} // vm
