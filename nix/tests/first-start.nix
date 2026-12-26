{ self, pkgs, lib }:
# The login screen of a new machine (lib/treehouse-screen): what it says while the internet, a sign-in or the coding agents
# are missing, that it says "ready" only when nothing is, and why the machine restarts by itself. Tailscale's answers come from
# a file, because the real one needs the internet; the whole way on a real installation is nix/tests/install-vm.py.
let
  tailscale = pkgs.writeShellScriptBin "tailscale" ''
    case $1 in
      status) cat /tmp/tailscale.json ;;
      up) echo up >> /tmp/tailscale-up; ${pkgs.jq}/bin/jq '.AuthURL = "https://login.tailscale.com/a/0123456789"' /tmp/tailscale.json > /tmp/new.json
          mv /tmp/new.json /tmp/tailscale.json; sleep infinity ;;
    esac
  '';
  # "is there internet" is a question to NixOS's cache: here it is a file too
  curl = pkgs.writeShellScriptBin "curl" ''
    case "$*" in *cache.nixos.org*) exec test -e /tmp/online ;; esac
    exec ${pkgs.curl}/bin/curl "$@"
  '';
in
pkgs.testers.runNixOSTest {
  name = "treehouse-first-start";
  nodes.oakbox = {
    imports = [ self.nixosModules.default ];
    virtualisation = { cores = 2; memorySize = 2048; };
    boot.loader.grub.enable = false;
    services.smartd.enable = lib.mkForce false;
    services.treehouse = {
      enable = true;
      owner = "ada";
      ownerPasswordlessSudo = true;
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      settings = { WEB_BIND = "127.0.0.1"; AUTO_UPDATE = "0"; };
    };
    systemd.services.treehouse-first-start.path = lib.mkBefore [ tailscale curl ];
    # the first download of the coding agents, which fails
    systemd.services.treehouse-tools-first.serviceConfig = {
      ExecStart = lib.mkForce "${pkgs.coreutils}/bin/false";
      Restart = lib.mkForce "no";
    };
    systemd.tmpfiles.rules = [ "f /tmp/tailscale.json 0644 root root - {\"BackendState\":\"NeedsLogin\"}" ];
  };
  testScript = ''
    import json

    def state():
        return json.loads(oakbox.succeed("treehouse-screen --json"))

    def shows(code, *words):
        oakbox.wait_until_succeeds(f"treehouse-screen --json | grep -q {code}", 180)
        for w in (code, *words):
            oakbox.wait_until_tty_matches("1", w)
        # the prompt is still there, below it
        oakbox.wait_until_tty_matches("1", "oakbox login:")

    oakbox.wait_for_unit("multi-user.target")
    shows("TH-53", "YOUR TURN", "network cable")
    oakbox.screenshot("no-internet")
    oakbox.succeed("touch /tmp/online")
    shows("TH-52", "login.tailscale.com/a/0123456789")
    oakbox.screenshot("sign-in")
    # the start isn't over while the coding agents download, and systemd would go on printing over the screen
    oakbox.succeed("systemd-run --unit=loud-unit true")
    assert "loud-unit" not in oakbox.get_tty_text("1")
    oakbox.succeed("""echo '{"BackendState":"Running"}' > /tmp/tailscale.json""")
    shows("TH-61", "SOMETHING IS MISSING")
    assert dict(map(tuple, state()["steps"]))["Coding agents"] == "missing"
    oakbox.succeed("""echo '{"agents":{"t3":{"current":"1.0.0"}},"last_update":{"ok":true}}' > /var/lib/sharedbox/tools.json""")
    shows("TH-60", "http://oakbox:8090/")
    oakbox.screenshot("ready")
    oakbox.wait_until_succeeds("test -s /var/lib/treehouse/first-start.json")
    oakbox.wait_until_fails("systemctl is-active treehouse-first-start.service")   # nothing left to watch

    with subtest("a planned restart, whoever asked for it, is on the screen until it is called off"):
        oakbox.succeed("shutdown -r +50")
        shows("TH-54", "planned for")
        oakbox.succeed("shutdown -c")
        shows("TH-60")

    with subtest("signed out later: a stranger at the keyboard gets no sign-in link"):
        oakbox.succeed("""echo '{"BackendState":"NeedsLogin"}' > /tmp/tailscale.json; rm /tmp/tailscale-up; systemctl restart treehouse-first-start""")
        shows("TH-56")
        oakbox.succeed("test ! -e /tmp/tailscale-up")

    with subtest("why it is about to restart"):
        oakbox.succeed("/usr/lib/sharedbox/treehouse-screen restarting health-gate")
        shows("TH-54", "couldn't be reached")
  '';
}
