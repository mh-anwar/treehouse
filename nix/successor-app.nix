# One opt-in application controls the movable services for the main role.
{ config, lib, pkgs, ... }:
let
  configured = config.services.successor-app.manifest;
  spec = if configured == null then { shared = []; members = {}; } else configured;
  run = "${pkgs.python3}/bin/python3 -I /usr/lib/sharedbox/sbsuccessorgroup.py";
  rows = map (unit: { inherit unit; owner = "group.shared"; }) spec.shared
    ++ lib.concatLists (lib.mapAttrsToList (owner: group:
      map (unit: { inherit unit owner; }) (group.start ++ group.onDemand)) spec.members);
  gates = suffix: lib.listToAttrs (map (row:
    lib.nameValuePair (lib.removeSuffix suffix row.unit) {
      wantedBy = lib.mkForce [];
      partOf = [ "sharedbox-app-guard.service" ];
      unitConfig.ConditionPathExists = "/run/sharedbox/successor-app/allow-${row.owner}";
    }) (builtins.filter (row: lib.hasSuffix suffix row.unit) rows));
  unitType = lib.types.strMatching "[A-Za-z0-9_][A-Za-z0-9_.@-]*[.](socket|service)";
  units = lib.types.listOf unitType;
in {
  options.services.successor-app.manifest = lib.mkOption {
    default = null;
    description = "Versioned commands and system units of the application that follows the main role.";
    type = lib.types.nullOr (lib.types.submodule {
      options = {
        version = lib.mkOption { type = lib.types.enum [ 1 ]; };
        id = lib.mkOption { type = lib.types.strMatching "[a-z][a-z0-9-]{0,30}"; };
        shared = lib.mkOption { type = units; default = []; };
        members = lib.mkOption { type = lib.types.attrsOf (lib.types.submodule {
          options = {
            start = lib.mkOption { type = units; };
            onDemand = lib.mkOption { type = units; default = []; };
          };
        }); };
        commands = lib.mkOption { type = lib.types.attrsOf (lib.types.listOf lib.types.str); };
      };
    });
  };
  config = lib.mkIf (configured != null) {
    assertions = [
      {
        assertion = spec.members != {} && lib.all (n:
          builtins.match "[a-z_][a-z0-9_-]*" n != null && (config.users.users.${n}.isNormalUser or false)
          && spec.members.${n}.start != []) (builtins.attrNames spec.members)
          && lib.allUnique (map (row: row.unit) rows);
        message = "Each registered member needs a normal account and distinct application units.";
      }
      {
        assertion = lib.all (name: builtins.hasAttr name spec.commands && spec.commands.${name} != []
          && lib.hasPrefix "/" (builtins.head spec.commands.${name}))
          [ "copy" "check" "install" "report" "returned" ];
        message = "Register absolute application commands for each successor operation.";
      }
    ];
    services.openssh.authorizedKeysFiles = [ "/run/sharedbox/successor-app/keys/member-%u" ];
    environment.etc."treehouse/successor-app.json".text = builtins.toJSON spec;
    environment.systemPackages = [ pkgs.python3 pkgs.openssh ];
    systemd.sockets = gates ".socket";
    systemd.services = (gates ".service") // {
      sharedbox-app-guard = {
        wantedBy = [ "multi-user.target" ];
        path = [ pkgs.systemd ];
        serviceConfig = {
          ExecStart = "${run} guard";
          ExecStopPost = "${run} stop";
          Restart = "on-failure";
          TimeoutStopSec = 5;
        };
      };
      sharedbox-app-refresh = {
        path = [ pkgs.openssh ];
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${run} refresh";
          Nice = 15;
          IOSchedulingClass = "idle";
        };
      };
    };
    systemd.timers.sharedbox-app-refresh = {
      wantedBy = [ "timers.target" ];
      timerConfig = { OnBootSec = "2min"; OnUnitInactiveSec = "2min"; };
    };
  };
}
