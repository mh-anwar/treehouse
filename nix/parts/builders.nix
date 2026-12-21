{ config, lib, pkgs, ... }:
# Nix builds on whichever of the owner's machines has room (docs/nixos.md 3.8; lib/sbnixremote.py). Agents type
# `nix build` as always: this machine's Nix daemon asks treehouse's hook per derivation and hands the build to
# another machine's daemon over SSH, on Tailscale. No service of its own and no new port. Without other machines in
# BOXES it does nothing.
let
  tcfg = config.services.treehouse;
  cfg = tcfg.nixBuilders;
  nix = config.nix.package;
in
{
  options.services.treehouse.nixBuilders = {
    enable = lib.mkEnableOption "Nix builds on the owner's other machines when they have more room" // {
      default = true;
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    # fed-sync makes this machine's key and exchanges public halves in the signed rosters when this file exists
    environment.etc."treehouse/nix-remote.json".text = builtins.toJSON {
      system = pkgs.stdenv.hostPlatform.system;
      features = config.nix.settings.system-features;
    };

    nix.settings = {
      build-hook = "${tcfg.package}/lib/sharedbox/sharedbox-nix-hook ${nix}/bin/nix __build-remote";
      # no such file: it only tells the hook that nobody chose builders of their own (`--builders ""` builds here)
      builders = lib.mkForce "@/etc/treehouse/nix-builders";
      # a builder fetches what the public cache has by itself instead of through the machine that asked
      builders-use-substitutes = true;
      # only root on the owner's other machines signs in as this account; the daemon there has already applied its
      # own rules to whoever asked. Friends are not trusted users anywhere.
      trusted-users = [ "treehouse-nix" ];
    };

    users.users.treehouse-nix = {
      isSystemUser = true;
      group = "treehouse-nix";
      home = "/var/empty";
      shell = pkgs.bashInteractive; # sshd starts ForceCommand with it
    };
    users.groups.treehouse-nix = { };

    # keys come from the signed rosters, each valid only from its machine's Tailscale address (authorized_keys)
    services.openssh.extraConfig = lib.mkAfter ''
      Match User treehouse-nix
        AuthenticationMethods publickey
        AuthorizedKeysFile /var/lib/treehouse/nix/authorized_keys
        ForceCommand ${nix}/bin/nix-daemon --stdio
        PermitTTY no
        AllowTcpForwarding no
        AllowStreamLocalForwarding no
        AllowAgentForwarding no
        X11Forwarding no
        PermitTunnel no
        PermitUserRC no
      Match all
    '';
    systemd.tmpfiles.rules = [ "d /var/lib/treehouse/nix 0755 root root -" "d /run/treehouse 0755 root root -" ];
  };
}
