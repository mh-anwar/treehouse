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
    tuneWired = lib.mkEnableOption "the wired port settings below (largest buffers, no EEE, UDP GRO forwarding, the fq queue)" // { default = true; };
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
    # A switch never restarts the network: that can take the addresses away from everything that is connected. NixOS does
    # it for a changed .link file too, which only udev reads, at the next start. Changed .network files are reloaded.
    (lib.mkIf config.systemd.network.enable {
      systemd.services.systemd-networkd.restartIfChanged = false;
    })
    (lib.mkIf cfg.tuneWired {
      # Every wired port, whoever runs the network (udev applies .link files, networkd isn't needed). It is also in
      # the initrd, which brings the port up for early-boot SSH: larger buffers restart a port that is already up.
      # Only the first matching .link file counts, so the names come from systemd's own 99-default.link.
      systemd.network.links."80-treehouse-wired" = {
        matchConfig = { Type = "ether"; Kind = "!*"; };
        linkConfig = {
          NamePolicy = "keep kernel database onboard slot path";
          AlternativeNamesPolicy = "database onboard slot path mac";
          MACAddressPolicy = "persistent";
          # Tailscale's advice for Linux: WireGuard packets stay batched on their way through the machine
          GenericReceiveOffloadUDPForwarding = true;
          GenericReceiveOffloadList = false;
        };
        # Many drivers start with 256 entries and drop packets in bursts (nixpkgs refuses "max" in linkConfig).
        # Energy-Efficient Ethernet adds wake-up latency, and makes some Intel ports (e1000e) lose the link.
        extraConfig = ''
          [Link]
          RxBufferSize=max
          TxBufferSize=max

          [EnergyEfficientEthernet]
          Enable=no
        '';
      };
      # A port keeps the queue it got when it first came up, and the initrd brings it up: without this there it keeps
      # the kernel's old pfifo_fast (no pacing for BBR, and one big transfer delays SSH).
      boot.initrd.kernelModules = [ "sch_fq" ];
      boot.initrd.systemd.contents."/etc/sysctl.d/60-treehouse-queue.conf".text = "net.core.default_qdisc = fq\n";
    })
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
      # DHCP on any Wi-Fi interface, so a different or replaced USB dongle just works (its name is wlx + its MAC). The
      # supplicant is systemd/sharedbox-wifi@.service, started by udev. Route metric 600, above the wired ports' 100:
      # traffic takes the cable, and when the cable goes networkd drops its routes and Wi-Fi takes over by itself.
      services.udev.extraRules = builtins.readFile ../../etc/udev-wifi.rules;
      systemd.network.networks."80-sharedbox-wifi" = {
        matchConfig = { Type = "wlan"; Name = "wl*"; };
        linkConfig.RequiredForOnline = "routable";
        networkConfig = { DHCP = "yes"; LinkLocalAddressing = "ipv6"; IPv6AcceptRA = true; };
        dhcpV4Config = { RouteMetric = 600; UseMTU = true; };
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
      # Realtek USB Wi-Fi (rtw88) loses its link in the driver's deep power saving. The driver also powers the chip
      # down while it has no connection (ips), with no setting to stop that, and sometimes can't wake it again:
      # net-guard re-plugs a spare adapter that hangs (lib/sharedbox-netguard, decide_spares).
      # The driver also moves the dongle to USB 3. USB 3 drowns out a 2.4 GHz network whenever the machine sends
      # a lot (a backup): the dongle then falls off the USB bus and the send fails. Stay on USB 2. It is fast
      # enough for the link, and it does not clash with 2.4 GHz.
      boot.extraModprobeConfig = ''
        options rtw88_core disable_lps_deep=y
        options rtw88_usb switch_usb_mode=N
      '';
    })
  ]);
}
