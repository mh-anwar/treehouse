{ config, lib, pkgs, ... }:
# A machine moved onto NixOS in place from another Linux (docs/nixos.md 7, `treehouse-convert`):
#  - its NixOS root is a folder (`subdir`) of the old root filesystem;
#  - the whole old filesystem is mounted at `oldRoot`, and the folders that hold people's data and treehouse's
#    state (homes, /srv, treehouse's config and state, agents, Tailscale's identity) are the old system's own
#    folders, bind-mounted: both systems see the same data, nothing is copied;
#  - until `promoted`, NixOS never touches the firmware's boot order (the old system stays the default and
#    every failure lands there), and the old boot loader stays on the EFI fallback path;
#  - the old system stays in the boot menu as "previous system".
let
  tcfg = config.services.treehouse;
  cfg = tcfg.converted;
  inherit (lib) mkOption types;
  esp = config.boot.loader.efi.efiSysMountPoint;
in
{
  options.services.treehouse.converted = {
    enable = lib.mkEnableOption "the layout of a machine converted in place from another Linux";
    device = mkOption { type = types.str; example = "/dev/disk/by-uuid/..."; description = "The old (and now shared) root filesystem."; };
    fsType = mkOption { type = types.str; default = "ext4"; };
    subdir = mkOption { type = types.str; default = "nixos"; description = "Folder of that filesystem that is NixOS's root."; };
    oldRoot = mkOption { type = types.str; default = "/old-os"; description = "Where the whole old filesystem is mounted."; };
    binds = mkOption {
      type = types.listOf types.str;
      default = [ "/home" "/srv" "/etc/sharedbox" "/var/lib/sharedbox" "/opt/sharedbox" "/var/lib/tailscale" ];
      description = "Folders that are the old system's own folders (shared, not copied).";
    };
    espDevice = mkOption { type = types.str; example = "/dev/disk/by-uuid/ABCD-1234"; description = "The EFI partition (shared with the old system)."; };
    promoted = mkOption {
      type = types.bool;
      default = false;
      description = ''
        false: NixOS is on trial. It boots only when chosen for one boot (firmware BootNext); it never changes the
        firmware's boot order, and it keeps the old boot loader on the EFI fallback path.
        true: NixOS is the machine's system; the boot order puts it first.
      '';
    };
    previousLoader = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "/EFI/ubuntu/shimx64.efi";
      description = "The old system's EFI loader, offered in the boot menu as \"previous system\".";
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    fileSystems = {
      "/" = { device = cfg.device; fsType = cfg.fsType; options = [ "X-mount.subdir=${cfg.subdir}" "noatime" ]; };
      ${cfg.oldRoot} = { device = cfg.device; fsType = cfg.fsType; options = [ "noatime" ]; };
      ${esp} = { device = cfg.espDevice; fsType = "vfat"; options = [ "umask=0077" "nofail" "x-systemd.device-timeout=30s" ]; };
    } // lib.listToAttrs (map (d: lib.nameValuePair d {
      device = "${cfg.oldRoot}${d}";
      fsType = "none";
      options = [ "bind" "x-systemd.requires-mounts-for=${cfg.oldRoot}" ];
      depends = [ cfg.oldRoot ];
    }) cfg.binds);

    boot.loader.systemd-boot.enable = true;
    boot.loader.efi.canTouchEfiVariables = cfg.promoted;
    boot.initrd.availableKernelModules = [ "ahci" "nvme" "xhci_pci" "ehci_pci" "usb_storage" "usbhid" "sd_mod" "sr_mod"
                                           "virtio_pci" "virtio_blk" "virtio_scsi" ];
    boot.kernelModules = [ "kvm-intel" "kvm-amd" ];

    boot.loader.systemd-boot.extraEntries = lib.mkIf (cfg.previousLoader != null) {
      # not named nixos-*: never picked as the default, only chosen from the menu or for one boot
      "previous-system.conf" = ''
        title previous system (before NixOS)
        sort-key zzz-previous
        efi ${cfg.previousLoader}
      '';
    };
    # On trial, `bootctl install/update` would put systemd-boot on the EFI fallback path; the old loader's
    # copy (saved by treehouse-convert) goes back, so a firmware that loses its boot entries still finds the
    # old system.
    boot.loader.systemd-boot.extraInstallCommands = lib.mkIf (!cfg.promoted) ''
      saved=${esp}/treehouse/fallback-before-nixos
      if [ -d "$saved" ]; then
        cp -a "$saved"/. ${esp}/EFI/BOOT/
      fi
    '';
  };
}
