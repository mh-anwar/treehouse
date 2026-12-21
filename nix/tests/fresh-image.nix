{ pkgs, lib, nixpkgs }:
# A disk image that looks like a fresh NixOS install (what the graphical or minimal installer leaves): UEFI with
# systemd-boot, a 1 GB EFI partition, NetworkManager, the person's own account in wheel with an SSH key, and
# /etc/nixos/configuration.nix as the installer writes it. For trying `treehouse-setup` end to end in a VM
# with internet access (nix/tests/fresh-vm.sh). Build: nix build .#test-fresh-image
let
  key = pkgs.runCommand "fresh-vm-key" { nativeBuildInputs = [ pkgs.openssh ]; } ''
    mkdir $out; ssh-keygen -q -t ed25519 -N "" -C fresh-vm -f $out/id
  '';
  pub = lib.fileContents "${key}/id.pub";
  configText = ''
    # Written by the NixOS installer (stand-in for the test image)
    { config, pkgs, lib, modulesPath, ... }:
    {
      imports = [ (modulesPath + "/profiles/qemu-guest.nix") ];
      boot.loader.systemd-boot.enable = true;
      boot.loader.efi.canTouchEfiVariables = true;
      fileSystems."/" = { device = "/dev/disk/by-label/nixos"; fsType = "ext4"; };
      fileSystems."/boot" = { device = "/dev/disk/by-label/ESP"; fsType = "vfat"; options = [ "fmask=0077" "dmask=0077" ]; };
      boot.growPartition = true;
      networking.hostName = "birchbox";
      networking.networkmanager.enable = true;
      time.timeZone = "UTC";
      services.openssh.enable = true;
      users.users.ada = {
        isNormalUser = true;
        extraGroups = [ "wheel" "networkmanager" ];
        openssh.authorizedKeys.keys = [ "${pub}" ];
      };
      security.sudo.wheelNeedsPassword = false;
      nixpkgs.hostPlatform = "x86_64-linux";
      system.stateVersion = "26.11";
    }
  '';
  configFile = pkgs.writeText "configuration.nix" configText;
  system = lib.nixosSystem {
    modules = [ ({ config, pkgs, lib, modulesPath, ... }: {
      imports = [ (modulesPath + "/profiles/qemu-guest.nix") ];
      boot.loader.systemd-boot.enable = true;
      boot.loader.efi.canTouchEfiVariables = true;
      fileSystems."/" = { device = "/dev/disk/by-label/nixos"; fsType = "ext4"; };
      fileSystems."/boot" = { device = "/dev/disk/by-label/ESP"; fsType = "vfat"; options = [ "fmask=0077" "dmask=0077" ]; };
      boot.growPartition = true;
      networking.hostName = "birchbox";
      networking.networkmanager.enable = true;
      time.timeZone = "UTC";
      services.openssh.enable = true;
      users.users.ada = { isNormalUser = true; extraGroups = [ "wheel" "networkmanager" ]; openssh.authorizedKeys.keys = [ pub ]; };
      security.sudo.wheelNeedsPassword = false;
      nixpkgs.hostPlatform = "x86_64-linux";
      system.stateVersion = "26.11";
    }) ];
  };
  image = import "${nixpkgs}/nixos/lib/make-disk-image.nix" {
    inherit pkgs lib configFile;
    config = system.config;
    partitionTableType = "efi";
    bootSize = "1024M";
    touchEFIVars = true;
    format = "qcow2";
    diskSize = 30720;
    copyChannel = false;
    installBootLoader = true;
  };
in
pkgs.runCommand "treehouse-test-fresh-image" { } ''
  mkdir $out
  ln -s ${image}/nixos.qcow2 $out/nixos.qcow2
  ln -s ${image}/efi-vars.fd $out/efi-vars.fd
  cp ${key}/id $out/key; cp ${key}/id.pub $out/key.pub
''
