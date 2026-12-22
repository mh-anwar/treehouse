{ config, lib, ... }:
# Deny by default; everything over Tailscale; SSH from private networks as the fallback when Tailscale or the
# internet is down (docs/nixos.md 3.3). SSH is keys only (machine.nix).
let
  tcfg = config.services.treehouse;
  cfg = tcfg.firewall;
  v4 = lib.filter (c: !(lib.hasInfix ":" c)) cfg.lanSshFrom;
  v6 = lib.filter (c: lib.hasInfix ":" c) cfg.lanSshFrom;
  quoted = lib.concatMapStringsSep ", " (n: "\"${n}\"");
  lanContainerPorts = "{ ${lib.concatMapStringsSep ", " toString cfg.lanContainerPorts} }";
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
    containerPorts = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Ports that containers of system Docker publish are reachable from this machine and over Tailscale only, whatever
        address they ask for. Off: a container that publishes on 0.0.0.0 is open to every network this machine is on.'';
    };
    lanContainerPorts = lib.mkOption {
      type = lib.types.listOf lib.types.port;
      default = [ ];
      example = [ 8123 ];
      description = "Published container ports (TCP and UDP) that the networks in lanSshFrom may reach too.";
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    networking.nftables.enable = true;
    # reload only NixOS's own tables: Docker's and Tailscale's rules stay in place across switches
    networking.nftables.flushRuleset = false;
    # a port a container publishes would skip the input filter and reach every network: containers publish on
    # this machine only unless a person asks for an address (docker run -p 100.64.0.5:3000:3000). Some programs always ask
    # for every address (the Supabase CLI: databases with a well-known password), which the table below closes.
    virtualisation.docker.daemon.settings.ip = lib.mkIf config.virtualisation.docker.enable (lib.mkDefault "127.0.0.1");
    # A published port is rewritten to the container's address before the input filter could see it, so it is judged where
    # it is forwarded, by where it comes in. Only new connections: a switch cuts none, and Docker's own rules stay as they
    # are. Containers' own traffic and each account's own Docker (its ports are ordinary programs' ports) don't pass here.
    networking.nftables.tables.treehouse-containers = lib.mkIf (cfg.containerPorts && config.virtualisation.docker.enable) {
      family = "inet";
      content = ''
        chain forward {
          type filter hook forward priority filter - 5; policy accept;
          ct state != new accept
          ct status & dnat == 0 accept
          iifname { ${quoted ([ "lo" "docker0" ] ++ config.networking.firewall.trustedInterfaces)} } accept
          iifname "br-*" accept
      '' + lib.optionalString (cfg.lanContainerPorts != [ ]) (lib.concatStrings [
        (lib.optionalString (v4 != [ ]) "    ip saddr { ${lib.concatStringsSep ", " v4} } ct original proto-dst ${lanContainerPorts} accept\n")
        (lib.optionalString (v6 != [ ]) "    ip6 saddr { ${lib.concatStringsSep ", " v6} } ct original proto-dst ${lanContainerPorts} accept\n")
      ]) + ''
          counter drop
        }
      '';
    };
    networking.firewall = {
      enable = true;
      trustedInterfaces = [ "tailscale0" ];
      allowedUDPPorts = [ config.services.tailscale.port ];
      allowPing = true;
      extraInputRules = lib.concatStrings [
        (lib.optionalString (v4 != [ ]) "ip saddr { ${lib.concatStringsSep ", " v4} } tcp dport ${ports} accept\n")
        (lib.optionalString (v6 != [ ]) "ip6 saddr { ${lib.concatStringsSep ", " v6} } tcp dport ${ports} accept\n")
        # an IPv6 port of a container without an IPv6 address is answered by Docker's own program on this machine
        (lib.optionalString (cfg.lanContainerPorts != [ ] && v4 != [ ]) "ip saddr { ${lib.concatStringsSep ", " v4} } meta l4proto { tcp, udp } th dport ${lanContainerPorts} accept\n")
        (lib.optionalString (cfg.lanContainerPorts != [ ] && v6 != [ ]) "ip6 saddr { ${lib.concatStringsSep ", " v6} } meta l4proto { tcp, udp } th dport ${lanContainerPorts} accept\n")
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
