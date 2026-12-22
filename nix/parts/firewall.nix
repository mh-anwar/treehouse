{ config, lib, ... }:
# Deny by default; everything over Tailscale; SSH from private networks as the fallback when Tailscale or the
# internet is down (docs/nixos.md 3.3). SSH is keys only (machine.nix).
let
  tcfg = config.services.treehouse;
  cfg = tcfg.firewall;
  v4 = lib.filter (c: !(lib.hasInfix ":" c)) cfg.lanSshFrom;
  v6 = lib.filter (c: lib.hasInfix ":" c) cfg.lanSshFrom;
  ports = "{ 22${lib.optionalString tcfg.recovery.initrdSsh.enable ", ${toString tcfg.recovery.initrdSsh.port}"} }";
in
{
  options.services.treehouse.firewall = {
    enable = lib.mkEnableOption "treehouse's firewall" // { default = true; };
    lanSshFrom = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "10.0.0.0/8" "172.16.0.0/12" "192.168.0.0/16" "fe80::/10" "fd00::/8" ];
      description = "Networks that may reach SSH directly (without Tailscale). Keys only either way.";
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    networking.nftables.enable = true;
    # reload only NixOS's own tables: Docker's and Tailscale's rules stay in place across switches
    networking.nftables.flushRuleset = false;
    # a port a container publishes would skip the input filter and reach every network: containers publish on
    # this machine only unless a person asks for an address (docker run -p 100.64.0.5:3000:3000)
    virtualisation.docker.daemon.settings.ip = lib.mkIf config.virtualisation.docker.enable (lib.mkDefault "127.0.0.1");
    networking.firewall = {
      enable = true;
      trustedInterfaces = [ "tailscale0" ];
      allowedUDPPorts = [ config.services.tailscale.port ];
      allowPing = true;
      extraInputRules = lib.concatStrings [
        (lib.optionalString (v4 != [ ]) "ip saddr { ${lib.concatStringsSep ", " v4} } tcp dport ${ports} accept\n")
        (lib.optionalString (v6 != [ ]) "ip6 saddr { ${lib.concatStringsSep ", " v6} } tcp dport ${ports} accept\n")
      ];
      logRefusedConnections = false;
    };
    services.openssh.openFirewall = false;
    # Tells treehouse-firewall-check (after a switch and at boot) that this firewall is meant to be running, and which
    # side SSH must get in from. Absent when the configuration ends up without it, whoever turned it off.
    environment.etc."treehouse/firewall" = lib.mkIf (config.networking.firewall.enable && config.networking.firewall.backend == "nftables") {
      text = if config.services.tailscale.enable then "tailscale\n" else "lan\n";
    };
  };
}
