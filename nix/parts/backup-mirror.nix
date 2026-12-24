{ config, lib, pkgs, ... }:
let
  cfg = config.services.treehouse;
  disk = cfg.backupMirror;
in {
  options.services.treehouse.backupMirror = lib.mkOption {
    type = lib.types.nullOr lib.types.str;
    default = null;
    example = "/data2";
    description = ''
      Mount point of a separate data disk for a second, independent copy of the newest snapshots
      this machine makes or keeps for other machines. Off by default. Never formats or erases a disk.
    '';
  };
  config = lib.mkIf (cfg.enable && disk != null) {
    assertions = [{
      assertion = builtins.match "/[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*" disk != null
        && lib.any (d: d.mountPoint == disk) cfg.dataDisks;
      message = "backupMirror must name a mount point in services.treehouse.dataDisks";
    }];
    systemd.services.sharedbox-backup-mirror = {
      description = "treehouse: second copies of completed backups";
      after = [ "network-online.target" "treehouse-setup.service" ];
      unitConfig.RequiresMountsFor = disk;
      path = [ pkgs.restic pkgs.util-linux pkgs.coreutils ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${pkgs.python3}/bin/python3 -I ${./backup-mirror.py} ${disk}";
        Nice = 19; IOSchedulingClass = "idle"; CPUWeight = 10; IOWeight = 10;
        CPUQuota = "150%"; MemoryHigh = "2G"; MemoryMax = "4G";
        UMask = "0077"; PrivateTmp = true; NoNewPrivileges = true; ProtectHome = true;
        CacheDirectory = "treehouse-mirror";
      };
    };
    systemd.timers.sharedbox-backup-mirror = {
      wantedBy = [ "timers.target" ];
      timerConfig = { OnCalendar = "*-*-* *:35:00"; RandomizedDelaySec = "5min"; Persistent = true; };
    };
  };
}
