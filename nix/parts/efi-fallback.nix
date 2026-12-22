{ config, lib, pkgs, ... }:
# The drive boots NixOS in any PC (docs/nixos.md 3.1): a firmware with no boot entry for this drive (the drive
# moved to another PC, NVRAM cleared or reset by a firmware update) starts the EFI removable path,
# \EFI\BOOT\BOOTX64.EFI. On a machine moved in place that path held the old system's shim, whose fbx64.efi then
# booted (and registered) the old system. Here it holds systemd-boot, so NixOS's own menu, boot counting, health
# gate and fallbacks decide, and the old system stays one menu entry away ("previous system", which chains its
# shim from \EFI\ubuntu).
#  - at every switch, after `bootctl`: systemd-boot is copied to the removable path (treehouse-efi-fallback);
#  - at every boot: the same (the old system, booted from the menu, may have put its own loader back), then a
#    firmware entry for \EFI\systemd\systemd-boot*.efi on this ESP when there is none, first in the boot order,
#    and never behind an entry for the old system's loader (what shim's fbx64.efi adds when it runs); then a second
#    entry for the copy, so a firmware that can't read the first file starts the copy.
# Only where NixOS owns the firmware's boot entries (boot.loader.efi.canTouchEfiVariables): a machine moved in
# place gets it at `promote`; before that the old system stays the default and keeps the removable path.
let
  tcfg = config.services.treehouse;
  cfg = tcfg.recovery;
  esp = config.boot.loader.efi.efiSysMountPoint;
  arch = pkgs.stdenv.hostPlatform.efiArch;
  old = if tcfg.converted.previousLoader != null then tcfg.converted.previousLoader else "";
  tool = pkgs.runCommand "treehouse-efi-fallback" { nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
    install -Dm755 ${../tools/treehouse-efi-fallback} $out/bin/treehouse-efi-fallback
    patchShebangs $out/bin
    wrapProgram $out/bin/treehouse-efi-fallback --set TREEHOUSE_EFI_ARCH ${arch} --prefix PATH : ${lib.makeBinPath
      [ pkgs.coreutils pkgs.util-linux pkgs.efibootmgr pkgs.gnugrep pkgs.gnused pkgs.gawk pkgs.diffutils ]}
  '';
  on = tcfg.enable && cfg.enable && cfg.efiFallback
       && config.boot.loader.systemd-boot.enable && config.boot.loader.efi.canTouchEfiVariables;
in
{
  options.services.treehouse.recovery.efiFallback = lib.mkOption {
    type = lib.types.bool;
    default = true;
    description = ''
      Keep systemd-boot on the EFI removable path (\EFI\BOOT\BOOTX64.EFI) and a firmware entry for it, so the
      drive boots NixOS in any PC (moved to another machine, NVRAM cleared). Only where NixOS owns the firmware's
      boot entries (boot.loader.efi.canTouchEfiVariables; a machine moved in place: once promoted).
    '';
  };

  config = lib.mkIf on {
    boot.loader.systemd-boot.extraInstallCommands = ''
      ${tool}/bin/treehouse-efi-fallback files ${lib.escapeShellArg esp} || true
    '';
    systemd.services.treehouse-efi-fallback = {
      description = "treehouse: the drive boots NixOS in any PC (systemd-boot on the EFI removable path, a firmware entry)";
      wantedBy = [ "multi-user.target" ];
      after = [ "local-fs.target" ];
      unitConfig.RequiresMountsFor = esp;
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${tool}/bin/treehouse-efi-fallback boot ${lib.escapeShellArg esp} ${lib.escapeShellArg old}";
      };
    };
    environment.systemPackages = [ tool ];
  };
}
