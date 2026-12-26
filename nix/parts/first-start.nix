{ config, lib, pkgs, ... }:
# The login screen of a machine says how far its setup is, what the person in front of it has to do, and in the end that it is
# ready (lib/treehouse-screen, docs/screen-codes.md): a new machine has no other way to say so. The text is one more file
# the login prompt shows by itself (/run/issue.d), so the prompt stays as it is.
let
  tcfg = config.services.treehouse;
in
{
  options.services.treehouse.firstStart.enable = lib.mkOption {
    type = lib.types.bool;
    default = true;
    description = "Show the state of the setup on the machine's login screen until everything is ready, and why it restarts by itself.";
  };

  config = lib.mkIf (tcfg.enable && tcfg.firstStart.enable) {
    systemd.services.treehouse-first-start = {
      description = "treehouse: how far the setup is, on the login screen";
      wantedBy = [ "multi-user.target" ];
      # not after network-online.target or treehouse-setup.service: that they aren't there yet is what it shows
      after = [ "basic.target" "getty.target" ];
      path = [ config.services.tailscale.package pkgs.util-linux pkgs.qrencode pkgs.curl pkgs.systemd pkgs.coreutils ];
      environment.PYTHONDONTWRITEBYTECODE = "1";
      serviceConfig = {
        ExecStart = "${tcfg.package}/lib/sharedbox/treehouse-screen watch";
        RuntimeDirectory = "treehouse";
        RuntimeDirectoryPreserve = true;
        Nice = 10;
        Restart = "on-failure";
        RestartSec = 30;
      };
    };
    # A planned restart (`shutdown -r +5`, whoever asked for it) starts it again, so that the screen says when and why.
    systemd.paths.treehouse-first-start = {
      wantedBy = [ "multi-user.target" ];
      pathConfig.PathExists = "/run/systemd/shutdown/scheduled";
    };
    environment.systemPackages = [
      (pkgs.runCommandLocal "treehouse-screen" { } "mkdir -p $out/bin; ln -s /usr/lib/sharedbox/treehouse-screen $out/bin/treehouse-screen")
    ];
  };
}
