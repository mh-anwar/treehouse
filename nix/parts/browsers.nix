{ config, lib, pkgs, ... }:
# Browsers of other machines' tests (lib/sbbrowser.py): one group for all of them, every account's together, that all other
# work on this machine comes before; and the way into it. An account can't leave its own group (user-UID.slice), and all
# accounts weigh the same, so without this a browser would compete with everybody else's work as an equal.
lib.mkIf config.services.treehouse.enable {
  systemd.slices.browsers = {
    description = "treehouse: browsers of other machines' tests, all together";
    sliceConfig = { CPUWeight = 20; IOWeight = 20; MemoryMax = "60%"; };     # 60%: SHARE in lib/sbbrowser.py
  };
  # One short program as root for each browser that starts: it takes no input, only moves whoever connected, or says no.
  systemd.sockets.treehouse-browsers = {
    description = "treehouse: places for browsers of other machines";
    wantedBy = [ "sockets.target" ];
    socketConfig = { ListenStream = "/run/treehouse/browsers.sock"; Accept = true; SocketMode = "0666"; };
  };
  systemd.services."treehouse-browsers@" = {
    description = "treehouse: a place for one browser";
    path = [ pkgs.systemd ];
    serviceConfig = {
      ExecStart = "${pkgs.python3}/bin/python3 -I /usr/lib/sharedbox/sharedbox-browser place";
      StandardInput = "socket";
      StandardError = "journal";
      TimeoutStartSec = 10;
      RuntimeMaxSec = 10;
      ProtectSystem = "strict";
      ReadWritePaths = [ "/run/treehouse" ];
      ProtectHome = true;
      PrivateNetwork = true;
      NoNewPrivileges = true;
      RestrictAddressFamilies = [ "AF_UNIX" ];
    };
  };
}
