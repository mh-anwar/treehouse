{ config, lib, pkgs, ... }:
# The plain machine settings a treehouse machine needs (docs/nixos.md 3.7).
let
  tcfg = config.services.treehouse;
  cfg = tcfg.machine;
  keep = tcfg.recovery.generations;
in
{
  options.services.treehouse.machine = {
    enable = lib.mkEnableOption "SSH, time, disk health, firmware updates, journal and store cleanup" // { default = true; };
    sshPasswords = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Allow SSH sign-in with a password (setup leaves it on only when the owner has no SSH key yet).";
    };
    cpuMitigations = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        CPU side-channel protections. false trades protection between accounts for ~5-15 % on older Intel CPUs:
        only for a machine shared with people you trust.
      '';
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    nix.settings = {
      experimental-features = [ "nix-command" "flakes" ];
      trusted-users = [ "root" ];
      auto-optimise-store = true;
      # The weekly cleanup below is too late for a day of VM tests (each leaves gigabytes of disk images), some of them
      # built for another machine. When a build finds less than min-free left, Nix deletes paths nothing refers to until
      # max-free is; what is installed, running or kept by a `result` link stays.
      min-free = lib.mkDefault (40 * 1024 * 1024 * 1024);
      max-free = lib.mkDefault (80 * 1024 * 1024 * 1024);
    };
    # Store cleanup by COUNT, never by age: the last versions always stay (an age rule deletes the only good
    # fallback of a machine nobody changed for a while).
    nix.gc.automatic = false;
    systemd.services.treehouse-nix-gc = {
      description = "Trim the Nix store, keeping the last ${toString keep} system versions";
      serviceConfig = { Type = "oneshot"; Nice = 19; IOSchedulingClass = "idle"; };
      script = ''
        ${config.nix.package}/bin/nix-env -p /nix/var/nix/profiles/system --delete-generations +${toString keep}
        ${config.nix.package}/bin/nix-store --gc
      '';
    };
    systemd.timers.treehouse-nix-gc = {
      wantedBy = [ "timers.target" ];
      timerConfig = { OnCalendar = "Sun 05:30"; Persistent = true; RandomizedDelaySec = "30min"; };
    };

    services.openssh = {
      enable = true;
      settings = {
        PasswordAuthentication = cfg.sshPasswords;
        KbdInteractiveAuthentication = false;
        PermitRootLogin = "prohibit-password";
        MaxStartups = "50:30:200";
        MaxSessions = 50;
        ClientAliveInterval = 20;
        ClientAliveCountMax = 6;
      };
    };

    boot.kernelParams = lib.optional (!cfg.cpuMitigations) "mitigations=off";

    services.chrony.enable = lib.mkDefault true;
    services.smartd.enable = lib.mkDefault true;
    services.fstrim.enable = lib.mkDefault true;
    services.fwupd.enable = lib.mkDefault true;
    # Intel's thermal daemon, as Ubuntu runs it (--adaptive): uses the firmware's thermal tables to cool through
    # RAPL power limits and P-states before the CPU hits its trip points. Skipped (not failed) on other CPUs.
    services.thermald.enable = lib.mkDefault pkgs.stdenv.hostPlatform.isx86;
    systemd.services.thermald.serviceConfig.ExecCondition =
      lib.mkIf config.services.thermald.enable "${pkgs.gnugrep}/bin/grep -q GenuineIntel /proc/cpuinfo";
    hardware.enableRedistributableFirmware = lib.mkDefault true;
    hardware.cpu.intel.updateMicrocode = lib.mkDefault (pkgs.stdenv.hostPlatform.isx86);
    hardware.cpu.amd.updateMicrocode = lib.mkDefault (pkgs.stdenv.hostPlatform.isx86);
    services.journald.settings.Journal = { SystemMaxUse = "2G"; Compress = true; };
    # SATA links at full speed: the kernel's default here,
    # med_power_with_dipm, is what made used SATA SSDs drop off the bus under load on this fleet's chipsets
    services.udev.extraRules = ''
      SUBSYSTEM=="scsi_host", KERNEL=="host*", TEST=="link_power_management_policy", RUN+="${pkgs.runtimeShell} -c 'echo max_performance > /sys%p/link_power_management_policy 2>/dev/null || :'"
    '';

    # extra disks: never formatted; a missing one never stops a boot
    fileSystems = lib.listToAttrs (map (d: lib.nameValuePair d.mountPoint {
      device = "/dev/disk/by-uuid/${d.uuid}";
      fsType = d.fsType;
      options = [ "nofail" "x-systemd.device-timeout=30s" "noatime" ];
    }) tcfg.dataDisks);
  };
}
