# Import alongside Dream on both machines. Inert without a roster.
{ config, lib, pkgs, ... }:
let
  names = config.services.dream-successor.members;
  run = "${pkgs.python3}/bin/python3 -I /usr/lib/sharedbox/sbsuccessorgroup.py";
  gate = name: {
    wantedBy = lib.mkForce [];
    partOf = [ "sharedbox-dream-guard.service" ];
    unitConfig.ConditionPathExists = "/run/sharedbox/dream/allow-${name}";
  };
  workers = lib.listToAttrs (map (n: lib.nameValuePair "dream-coding-worker-${n}" (gate n)) names);
in {
  options.services.dream-successor.members = lib.mkOption {
    type = lib.types.listOf (lib.types.strMatching "[a-z_][a-z0-9_-]*");
    default = [];
    description = "All Dream accounts covered by the shared main permit.";
  };
  config = lib.mkIf (names != []) {
    assertions = [ {
      assertion = names == (config.services.dream-coding.members or names)
        && lib.all (name: config.users.users.${name}.isNormalUser) names;
      message = "Cover every Dream member under their own normal account.";
    } ];
    environment.etc."treehouse/dream-successor.json".text = builtins.toJSON names;
    environment.systemPackages = [ pkgs.python3 pkgs.openssh pkgs.sqlite pkgs.git ];
    systemd.sockets = workers;
    systemd.services = workers // {
      dream-coding-gate = gate "group.shared";
      dream-coding-hub = gate "group.shared";
      sharedbox-dream-guard = {
        wantedBy = [ "multi-user.target" ];
        path = [ pkgs.systemd ];
        serviceConfig = {
          ExecStart = "${run} guard";
          ExecStopPost = "${run} stop";
          Restart = "on-failure";
          TimeoutStopSec = 5;
        };
      };
      sharedbox-dream-refresh = {
        path = [ pkgs.openssh ];
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${run} refresh";
          Nice = 15;
          IOSchedulingClass = "idle";
        };
      };
    };
    systemd.timers.sharedbox-dream-refresh = {
      wantedBy = [ "timers.target" ];
      timerConfig = { OnBootSec = "10min"; OnUnitInactiveSec = "10min"; };
    };
  };
}
