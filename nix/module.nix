{ self }:
# nixosModules.default: everything that makes a NixOS machine a treehouse machine (docs/nixos.md).
# Every part has its own enable switch under services.treehouse; nothing here names a machine, person or key.
{ config, lib, pkgs, ... }:
let
  cfg = config.services.treehouse;
  inherit (lib) mkOption mkEnableOption types;
in
{
  imports = [
    ./parts/core.nix
    ./parts/first-start.nix
    ./parts/machine.nix
    ./parts/backup-mirror.nix
    ./parts/recovery.nix
    ./parts/rescue.nix
    ./parts/firewall.nix
    ./parts/network.nix
    ./parts/memory.nix
    ./parts/devbox.nix
    ./parts/builders.nix
    ./parts/browsers.nix
    ./parts/converted.nix
    ./parts/efi-fallback.nix
  ];

  options.services.treehouse = {
    enable = mkEnableOption "treehouse (docs/nixos.md)";

    package = mkOption {
      type = types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.treehouse;
      defaultText = lib.literalExpression "treehouse.packages.\${system}.treehouse";
      description = "treehouse's code.";
    };

    owner = mkOption {
      type = types.str;
      example = "ada";
      description = ''
        The owner account (uid 1000). It is treehouse's admin, its SSH keys open the rescue system and
        early-boot SSH, and it may use sudo.
      '';
    };

    ownerKeys = mkOption {
      type = types.listOf types.str;
      default = [ ];
      description = ''
        SSH public keys of the owner (laptops, the owner account on their other machines). Added to the owner
        account, root, early-boot SSH and the rescue system. Keys in the owner account's ~/.ssh/authorized_keys count
        too: they are copied to the rescue system and early-boot SSH at every switch.
      '';
    };

    ownerPasswordlessSudo = mkOption {
      type = types.bool;
      default = false;
      description = "Let the owner (and so the owner account's agents) use sudo without a password.";
    };

    settings = mkOption {
      type = types.attrsOf (types.oneOf [ types.str types.int types.bool ]);
      default = { };
      example = { MAIL_TO = "ada@example.net"; SCHEDULED_REBOOT_DAYS = "Sun"; };
      description = ''
        treehouse settings (keys of sharedbox.conf) fixed by this configuration. They win over
        /etc/sharedbox/sharedbox.conf, and the dashboard and `box` show them as set by the system configuration
        and refuse to change them. Keys not listed here stay changeable at runtime.
      '';
    };

    quiet = mkOption {
      type = types.bool;
      default = true;
      description = ''
        Near-silent by default: the owner hears right away only about emergencies (a failing disk, a disk filling up,
        a security hole being exploited, a machine that couldn't fix itself) and decisions only a person can make.
        Everything routine (restarts it recovered from, rolled-back updates, installs for one account) waits for one
        daily digest, sent only when something happened. false: every report and alert as it happens (NOTIFY=all).
      '';
    };

    extraPackages = mkOption {
      type = types.listOf types.str;
      default = [ ];
      example = [ "postgresql" "graphviz" ];
      description = ''
        Extra nixpkgs attribute names installed system-wide. Package requests (`box request install`) add to
        this list through /etc/nixos/treehouse-packages.json.
      '';
    };

    dataDisks = mkOption {
      type = types.listOf (types.submodule {
        options = {
          mountPoint = mkOption { type = types.str; example = "/data"; };
          uuid = mkOption { type = types.str; };
          fsType = mkOption { type = types.str; default = "ext4"; };
        };
      });
      default = [ ];
      description = ''
        Extra disks, mounted by filesystem UUID with nofail and a 30 s device timeout: a missing or dead disk can
        never stop a boot. Never formatted by treehouse.
      '';
    };

    serviceIds = {
      sharedbox = mkOption { type = types.nullOr types.int; default = null; description = "uid of the sharedbox service account (null: NixOS picks a free one)."; };
      sharedboxGroup = mkOption { type = types.nullOr types.int; default = null; };
      sbshared = mkOption { type = types.nullOr types.int; default = null; description = "uid of the account shared servers run as."; };
      sbsharedGroup = mkOption { type = types.nullOr types.int; default = null; };
      friends = mkOption { type = types.nullOr types.int; default = null; description = "gid of the friends group."; };
      sshUsers = mkOption { type = types.nullOr types.int; default = null; description = "gid of the ssh-users group."; };
    };

    ownerUid = mkOption {
      type = types.int;
      default = 1000;
      description = "The owner account's uid (setup keeps the one the account already has).";
    };

    ownerSubIdStart = mkOption {
      type = types.int;
      default = 100000;
      description = ''
        First of the owner account's 65536 subordinate uids and gids (rootless containers). A converted machine keeps the
        old system's value, so files its rootless containers made keep their owners.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    services.treehouse.rescue.image = lib.mkDefault self.packages.${pkgs.stdenv.hostPlatform.system}.rescue;
    # treehouse-switch (every change, with automatic rollback), treehouse-setup, treehouse-convert
    environment.systemPackages = [ self.packages.${pkgs.stdenv.hostPlatform.system}.setup ];
    assertions = [
      { assertion = cfg.owner != "" && cfg.owner != "root"; message = "services.treehouse.owner must name a normal account"; }
      # everything in the configuration ends up in the world-readable Nix store, and friends are local users
      { assertion = builtins.all (k: builtins.match ".*(TOKEN|PASSWORD|SECRET|PASSPHRASE|PRIVATE|_KEY)$" k == null)
          (builtins.attrNames cfg.settings);
        message = "services.treehouse.settings must not hold secrets (they would be readable by every account); put them in /etc/sharedbox as files, as the dashboard does"; }
    ];
  };
}
