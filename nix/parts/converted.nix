{ config, lib, pkgs, ... }:
# A machine moved onto NixOS in place from another Linux (docs/nixos.md 7, `treehouse-convert`):
#  - its NixOS root is a folder (`subdir`) of the old root filesystem;
#  - the whole old filesystem is mounted at `oldRoot`, and the folders that hold people's data and treehouse's
#    state (homes, /srv, treehouse's config and state, agents, Tailscale's identity) are the old system's own
#    folders, bind-mounted: both systems see the same data, nothing is copied;
#  - until `promoted`, NixOS never touches the firmware's boot order (the old system stays the default and
#    every failure lands there), and the old boot loader stays on the EFI fallback path; once promoted,
#    systemd-boot takes that path (efi-fallback.nix), so the drive boots NixOS in any PC;
#  - the old system stays in the boot menu as "previous system" until treehouse-remove-old takes it off (7.2).
# On a legacy-BIOS machine (`boot = "bios"`) the old system's GRUB stays the boot loader and nothing is ever written
# to an MBR (unless somebody runs treehouse-grub-disk by hand, 7.3): NixOS keeps its kernels and its own GRUB entries
# file in /boot/nixos on the old /boot partition, which the old grub.cfg sources (treehouse-grub-entries; docs/nixos.md
# 7.1). One-time boots are GRUB's next_entry.
let
  tcfg = config.services.treehouse;
  cfg = tcfg.converted;
  inherit (lib) mkOption types;
  esp = config.boot.loader.efi.efiSysMountPoint;
  bios = cfg.boot == "bios";
  bootUuid = lib.removePrefix "/dev/disk/by-uuid/" (toString cfg.bootDevice);
  grubEntries = pkgs.runCommand "treehouse-grub-entries" { buildInputs = [ pkgs.python3 ]; nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
    install -Dm755 ${../tools/treehouse-grub-entries} $out/bin/treehouse-grub-entries
    patchShebangs $out/bin
    wrapProgram $out/bin/treehouse-grub-entries --prefix PATH : ${lib.makeBinPath [ pkgs.coreutils pkgs.util-linux ]}
  '';
  # only these two of GRUB's tools: never grub-mkconfig or grub-install on NixOS (the old system's grub.cfg and
  # MBR are the old system's; treehouse code that finds grub-mkconfig on the PATH would rewrite its menu)
  grubTools = pkgs.runCommand "treehouse-grub-tools" { } ''
    mkdir -p $out/bin
    ln -s ${pkgs.grub2}/bin/grub-editenv ${pkgs.grub2}/bin/grub-script-check $out/bin/
  '';
  # NixOS's own GRUB on the disk, in place of the old system's (docs/nixos.md 7.3)
  grubDisk = pkgs.runCommand "treehouse-grub-disk" { buildInputs = [ pkgs.python3 ]; nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
    install -Dm755 ${../tools/treehouse-grub-disk} $out/bin/treehouse-grub-disk
    patchShebangs $out/bin
    wrapProgram $out/bin/treehouse-grub-disk --set TREEHOUSE_GRUB ${pkgs.grub2} --prefix PATH : ${lib.makeBinPath [ pkgs.coreutils pkgs.util-linux pkgs.grub2 ]}
  '';
  rescueImg = tcfg.rescue.image;
  grubEntriesConfig = pkgs.writeText "treehouse-grub-entries.json" (builtins.toJSON {
    bootMount = "/boot";
    dir = "nixos";
    inherit bootUuid;
    inherit (cfg) promoted;
    ownMenu = cfg.ownBootMenu;
    generations = tcfg.recovery.generations;
    reserveMB = if cfg.ownBootMenu then 100 else cfg.bootReserveMB;   # no old system left to update its kernels
    profile = "/nix/var/nix/profiles/system";
    lastGood = "/nix/var/nix/profiles/system-profiles/last-good";
    stateDir = "/var/lib/treehouse/boot";
    grubScriptCheck = "${pkgs.grub2}/bin/grub-script-check";
    rescue = if tcfg.rescue.enable then {
      kernel = "${rescueImg}/bzImage"; initrd = "${rescueImg}/initrd"; cmdline = rescueImg.cmdline;
    } else null;
    previous = cfg.previousLinux;
  });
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
    boot = mkOption {
      type = types.enum [ "uefi" "bios" ];
      default = "uefi";
      description = ''
        How the machine's firmware boots. uefi: systemd-boot on the old EFI partition, one-time boots with
        BootNext. bios: the old system's GRUB stays the boot loader; NixOS's entries live in /boot/nixos on
        the old /boot partition (bootDevice) and one-time boots use GRUB's next_entry.
      '';
    };
    espDevice = mkOption { type = types.nullOr types.str; default = null; example = "/dev/disk/by-uuid/ABCD-1234"; description = "The EFI partition (shared with the old system); uefi only."; };
    bootDevice = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "/dev/disk/by-uuid/e381caf9-db2f-4dd3-a2fa-2931ae693fa2";
      description = "bios only: the old system's /boot partition (by UUID), where GRUB reads its configuration.";
    };
    bootFsType = mkOption { type = types.str; default = "ext4"; };
    bootReserveMB = mkOption {
      type = types.int;
      default = 500;
      description = "bios only: room NixOS always leaves free on the /boot partition, for the old system's own kernel updates (one Ubuntu kernel with its initrds and their temporary copies is about 400 MB).";
    };
    previousLinux = mkOption {
      type = types.nullOr (types.submodule {
        options = {
          kernel = mkOption { type = types.str; example = "/vmlinuz"; description = "Path on the /boot partition."; };
          initrd = mkOption { type = types.str; example = "/initrd.img"; };
          args = mkOption { type = types.str; description = "Its kernel command line (without BOOT_IMAGE)."; };
          title = mkOption { type = types.str; default = "previous system (before NixOS)"; };
        };
      });
      default = null;
      description = "bios only: the old system, as an entry of NixOS's own (treehouse-nixos-previous).";
    };
    ownBootMenu = mkOption {
      type = types.bool;
      default = false;
      description = ''
        bios only: NixOS writes GRUB's menu itself (/boot/grub/grub.cfg), with its own boot counter and the rescue
        system as the last stage, instead of being sourced by the old system's. treehouse-remove-old prepare sets it.
      '';
    };
    promoted = mkOption {
      type = types.bool;
      default = false;
      description = ''
        false: NixOS is on trial. It boots only when chosen for one boot (firmware BootNext); it never changes the
        firmware's boot order, and it keeps the old boot loader on the EFI fallback path.
        true: NixOS is the machine's system; the boot order puts it first, and systemd-boot is also on the EFI
        fallback path with a firmware entry re-created when missing (recovery.efiFallback), so the drive boots
        NixOS in any PC.
        bios: not used by treehouse-convert, which promotes by writing /var/lib/treehouse/boot/promoted (runtime
        state, so that promoting doesn't make a new version that would have to prove itself first).
      '';
    };
    previousLoader = mkOption {
      type = types.nullOr types.str;
      default = null;
      example = "/EFI/ubuntu/shimx64.efi";
      description = "The old system's EFI loader, offered in the boot menu as \"previous system\".";
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) (lib.mkMerge [ {
    assertions = [
      { assertion = bios || cfg.espDevice != null; message = "services.treehouse.converted.espDevice is needed with boot = \"uefi\""; }
      { assertion = !bios || (cfg.bootDevice != null && lib.hasPrefix "/dev/disk/by-uuid/" cfg.bootDevice);
        message = "services.treehouse.converted.bootDevice (/dev/disk/by-uuid/...) is needed with boot = \"bios\""; }
    ];
    fileSystems = {
      "/" = { device = cfg.device; fsType = cfg.fsType; options = [ "X-mount.subdir=${cfg.subdir}" "noatime" ]; };
      ${cfg.oldRoot} = { device = cfg.device; fsType = cfg.fsType; options = [ "noatime" ]; };
    } // lib.listToAttrs (map (d: lib.nameValuePair d {
      device = "${cfg.oldRoot}${d}";
      fsType = "none";
      options = [ "bind" "x-systemd.requires-mounts-for=${cfg.oldRoot}" ];
      depends = [ cfg.oldRoot ];
    }) cfg.binds);

    # The old system's sudo, su and the like never get another security fix, and everyone can reach them there: their
    # setuid bits stop counting once the machine is up. Not a mount option above, because the folders bound from it
    # (/home) would inherit it, and programs in people's containers need theirs.
    systemd.services.treehouse-old-system-nosuid = {
      description = "treehouse: the old system's setuid programs give nobody root";
      wantedBy = [ "multi-user.target" ];
      before = [ "sshd.service" ];
      unitConfig.RequiresMountsFor = [ cfg.oldRoot ] ++ cfg.binds;
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${pkgs.util-linux}/bin/mount -o remount,bind,nosuid,noatime ${cfg.oldRoot}";
      };
    };

    boot.initrd.availableKernelModules = [ "ahci" "nvme" "xhci_pci" "ehci_pci" "usb_storage" "usbhid" "sd_mod" "sr_mod"
                                           "virtio_pci" "virtio_blk" "virtio_scsi" "dm_mod" ];
    boot.kernelModules = [ "kvm-intel" "kvm-amd" ];
  }

  (lib.mkIf bios {
    # the old /boot partition: GRUB's configuration, the old kernels, and NixOS's folder /boot/nixos
    fileSystems."/boot" = { device = cfg.bootDevice; fsType = cfg.bootFsType; options = [ "nofail" "x-systemd.device-timeout=30s" "noatime" ]; };
    boot.loader.grub.enable = false;
    boot.loader.systemd-boot.enable = false;
    boot.loader.external = {
      enable = true;
      installHook = pkgs.writeShellScript "treehouse-install-bootloader" ''
        exec ${grubEntries}/bin/treehouse-grub-entries --config ${grubEntriesConfig} "$@"
      '';
    };
    # treehouse-grub-entries appends each version's initrd secrets (early-boot SSH's host key) to its initrd copy
    boot.loader.supportsInitrdSecrets = true;
    # the bless and boot-ok steps (recovery.nix) rewrite the entries with the running version's settings
    environment.etc."treehouse/grub-entries.json".source = grubEntriesConfig;
    environment.systemPackages = [ grubEntries grubTools ] ++ lib.optional cfg.ownBootMenu grubDisk;
    systemd.tmpfiles.rules = [ "d /var/lib/treehouse/boot 0755 root root -" ];
  })

  (lib.mkIf (!bios) {
    fileSystems.${esp} = { device = cfg.espDevice; fsType = "vfat"; options = [ "umask=0077" "nofail" "x-systemd.device-timeout=30s" ]; };
    boot.loader.systemd-boot.enable = true;
    boot.loader.efi.canTouchEfiVariables = cfg.promoted;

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
  }) ]);
}
