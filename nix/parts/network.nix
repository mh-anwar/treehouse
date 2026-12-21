{ config, lib, ... }:
# Wired networking that survives a replaced or renamed NIC, and a fixed link-local address peers can always
# reach (docs/nixos.md 3.4). Off by default: setup turns it on for machines with a wired link. Wi-Fi stays
# with the person's own setup (NetworkManager). Tailscale is always on.
let
  tcfg = config.services.treehouse;
  cfg = tcfg.network;
  wired = {
    DHCP = "yes";
    IPv6AcceptRA = true;
    LinkLocalAddressing = "yes";
    IPv6LinkLocalAddressGenerationMode = "eui64";
  };
in
{
  options.services.treehouse.network.enable = lib.mkEnableOption "treehouse's wired network (systemd-networkd, DHCP on every ethernet port)";

  config = lib.mkIf tcfg.enable (lib.mkMerge [
    {
      services.tailscale = {
        enable = true;
        openFirewall = false; # firewall.nix allows its port
        useRoutingFeatures = lib.mkDefault "none";
      };
    }
    (lib.mkIf cfg.enable {
      networking.useNetworkd = true;
      networking.useDHCP = false;
      networking.networkmanager.unmanaged = [ "type:ethernet" ];
      systemd.network.enable = true;
      systemd.network.wait-online = { anyInterface = true; timeout = 30; };
      # Every ethernet port: a replaced or renamed NIC still gets online. The DHCP client id comes from the
      # machine-id, so the router keeps giving the same address.
      systemd.network.networks."90-treehouse-wired" = {
        matchConfig = { Type = "ether"; Kind = "!*"; };
        networkConfig = wired;
        dhcpV4Config.RouteMetric = 100;
        # online = any one port routable (wait-online.anyInterface)
        linkConfig.RequiredForOnline = "routable";
      };
      services.resolved.enable = true;
    })
  ]);
}
