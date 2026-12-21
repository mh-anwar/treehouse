{ config, lib, pkgs, ... }:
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
  options.services.treehouse.network = {
    enable = lib.mkEnableOption "treehouse's wired network (systemd-networkd, DHCP on every ethernet port)";
    wifi = lib.mkEnableOption ''
      treehouse's Wi-Fi for any dongle, as on other distros: wpa_supplicant on every Wi-Fi interface the moment it
      appears, with /etc/sharedbox/wifi/wpa_supplicant.conf (root-only, never in the Nix store), DHCP through
      systemd-networkd at a lower priority than a cable. Needs network.enable'';
  };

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
    (lib.mkIf (cfg.enable && cfg.wifi) {
      # the same pieces install.sh puts in place elsewhere (etc/udev-wifi.rules, etc/networkd-wifi.network,
      # systemd/sharedbox-wifi@.service)
      services.udev.extraRules = builtins.readFile ../../etc/udev-wifi.rules;
      systemd.network.networks."80-sharedbox-wifi" = {
        matchConfig = { Type = "wlan"; Name = "wl*"; };
        linkConfig.RequiredForOnline = "routable";
        networkConfig = { DHCP = "yes"; LinkLocalAddressing = "ipv6"; IPv6AcceptRA = true; };
        dhcpV4Config = { RouteMetric = 600; UseMTU = true; };
        dhcpV6Config.RouteMetric = 600;
        ipv6AcceptRAConfig.RouteMetric = 600;
      };
      systemd.services."sharedbox-wifi@" = {
        overrideStrategy = "asDropin";
        # the config may sit on a mounted folder (a converted machine): wait for it; the store path, not
        # /usr/sbin through envfs, which may not be mounted yet when udev starts this
        unitConfig.RequiresMountsFor = [ "/etc/sharedbox/wifi" ];
        serviceConfig.ExecStart = [ "" "${pkgs.wpa_supplicant}/bin/wpa_supplicant -c /etc/sharedbox/wifi/wpa_supplicant.conf -i %I -D nl80211,wext" ];
      };
      environment.systemPackages = [ pkgs.wpa_supplicant pkgs.iw ];
      hardware.enableRedistributableFirmware = lib.mkDefault true;
    })
  ]);
}
