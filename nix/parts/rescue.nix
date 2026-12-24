{ config, lib, pkgs, ... }:
# The rescue system (nix/rescue-image.nix) as a boot entry on the EFI partition (docs/nixos.md 3.2).
# The entry's file name matches loader.conf's `default nixos-*`, it has no boot counter (so it is never "bad"),
# and its sort key sorts it after every NixOS version: systemd-boot picks it by itself only when every version
# has used up its tries. One boot from a running system: `bootctl set-oneshot nixos-zz-rescue.conf`.
let
  tcfg = config.services.treehouse;
  cfg = tcfg.rescue;
  img = cfg.image;
  # a legacy-BIOS machine moved in place: treehouse-grub-entries puts the rescue system in /boot/nixos/rescue and
  # gives it the GRUB entry treehouse-nixos-rescue (converted.nix)
  grubMode = tcfg.converted.enable && tcfg.converted.boot == "bios";
in
{
  options.services.treehouse.rescue = {
    enable = lib.mkEnableOption "the rescue system on the EFI partition" // { default = true; };
    image = lib.mkOption {
      type = lib.types.package;
      description = "The rescue system: a package with bzImage, initrd and cmdline (treehouse's packages.<system>.rescue).";
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) (lib.mkMerge [ (lib.mkIf grubMode {
    environment.systemPackages = [
      (pkgs.writeShellScriptBin "treehouse-rescue-next-boot" ''
        # boot the rescue system once at the next restart (it reboots back by itself after 30 minutes unclaimed)
        set -e
        ${pkgs.grub2}/bin/grub-editenv /boot/grub/grubenv set next_entry=treehouse-nixos-rescue
        echo "The next restart boots the rescue system once. Restart now with: systemctl reboot"
      '')
    ];
  })
  (lib.mkIf config.boot.loader.systemd-boot.enable {
    boot.loader.systemd-boot.extraFiles = {
      "efi/treehouse-rescue/bzImage" = "${img}/bzImage";
      "efi/treehouse-rescue/initrd" = "${img}/initrd";
    };
    boot.loader.systemd-boot.extraEntries."nixos-zz-rescue.conf" = ''
      title treehouse rescue (runs from RAM; SSH as root with the owner account's keys)
      version 0
      sort-key zz-treehouse-rescue
      linux /efi/treehouse-rescue/bzImage
      initrd /efi/treehouse-rescue/initrd
      options ${img.cmdline}
    '';
    environment.systemPackages = [
      (pkgs.writeShellScriptBin "treehouse-rescue-next-boot" ''
        # boot the rescue system once at the next restart (it reboots back by itself after 30 minutes unclaimed)
        set -e
        ${config.systemd.package}/bin/bootctl set-oneshot nixos-zz-rescue.conf
        echo "The next restart boots the rescue system once. Restart now with: systemctl reboot"
      '')
    ];
  }) ]);
}
