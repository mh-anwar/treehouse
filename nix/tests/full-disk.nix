{ self, pkgs, lib }:
# A disk that fills up, and other things nobody notices until it is too late, on one real treehouse machine:
# one account fills the disk; the reserve (lib/sbreserve.py) is let go by the minute timer, another account's T3, which had to
# start on the full disk, comes back by itself, and the problem list says what grew. A data drive that isn't mounted, a
# program stuck on a drive that doesn't answer (lib/sbwarn.py). The machine doesn't sleep, and its power button works.
#
# T3 can't be downloaded in the test. The stand-in does what the real one was seen to do on a full disk (docs/nixos.md 3.7):
# it writes its settings first and exits when that fails; once it runs it stays up, and only saving fails.
let
  t3 = pkgs.writeScript "t3" ''
    #!${pkgs.python3}/bin/python3
    import http.server, os, socketserver, sqlite3, sys, time
    if sys.argv[1:2] != ["serve"]:
        print("Pairing URL: http://100.64.0.1:1/pair#token=x" if sys.argv[1:2] == ["pair"] else "0.1.17"); sys.exit(0)
    d = os.path.expanduser("~/.t3/userdata"); os.makedirs(d, exist_ok=True)
    time.sleep(8)   # what the real one needs before it gives up
    with open(d + "/settings.new", "w") as f:   # a new file: writing over the old one would reuse its space
        f.write("{}" + " " * 20000); f.flush(); os.fsync(f.fileno())
    os.replace(d + "/settings.new", d + "/settings.json")
    con = sqlite3.connect(d + "/stand-in.sqlite", isolation_level=None)
    con.execute("PRAGMA journal_mode=WAL"); con.execute("CREATE TABLE IF NOT EXISTS m (x)")
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            code = 200
            if self.path == "/save":
                try:
                    con.execute("INSERT INTO m VALUES (?)", ("x" * 200000,))
                except sqlite3.Error as e:
                    print(e, flush=True); code = 507
            self.send_response(code); self.send_header("Content-Length", "0"); self.end_headers()
        def log_message(self, *a):
            pass
    socketserver.TCPServer.allow_reuse_address = True   # not HTTPServer: it asks DNS for its own name first
    socketserver.TCPServer((os.environ["T3CODE_HOST"], int(os.environ["T3CODE_PORT"])), H).serve_forever()
  '';
  uuid = "0f0f0f0f-1111-4222-8333-444444444444";
in
pkgs.testers.runNixOSTest {
  name = "treehouse-full-disk";
  nodes.machine = { pkgs, ... }: {
    imports = [ self.nixosModules.default ];
    virtualisation = {
      cores = 2; memorySize = 2048;
      diskSize = 12288;   # sparse; from 8 GB on a disk has a reserve
      emptyDiskImages = [ 600 200 ];
      fileSystems."/data" = { device = "/dev/disk/by-uuid/${uuid}"; fsType = "ext4"; options = [ "nofail" "x-systemd.device-timeout=5s" ]; };
    };
    # core.nix's /usr/bin (every system program): a VM replaces all of fileSystems, and T3's unit runs seq, sleep and curl
    fileSystems = lib.mkVMOverride {
      "/usr/bin".options = lib.mkOverride 9 [ "bind-mount=/bin" "fallback-path=/run/treehouse-bin" "nofail" ];
    };
    networking.hostName = "birchbox";
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = "100.64.0.1"; prefixLength = 24; } ];
    networking.firewall.trustedInterfaces = [ "eth1" ];
    environment.systemPackages = [ pkgs.lvm2 (lib.hiPrio (pkgs.writeShellScriptBin "tailscale" ''[ "$1" != ip ] || echo 100.64.0.1'')) ];
    systemd.tmpfiles.rules = [ "L+ /usr/local/bin/t3 - - - - ${t3}" ];
    boot.loader.grub.enable = false;
    services.treehouse = {
      enable = true;
      owner = "ada";
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      dataDisks = [ { mountPoint = "/data"; inherit uuid; } ];
      settings = { WEB_BIND = "100.64.0.1"; ADMIN_USERS = "ada"; AUTO_UPDATE = "0"; PROBLEM_AGENT = "on"; };
    };
    services.smartd.enable = lib.mkForce false;
  };
  testScript = ''
    import json, time
    HEALTH = "/usr/lib/sharedbox/sharedbox-health"
    RESERVE = "/var/lib/treehouse/disk-reserve"

    def reserve():
        return json.loads(machine.succeed("cat /var/lib/sharedbox/disk-reserve.json"))["/"]

    def problems():
        """This machine's list, after its hourly check: {kind: the newest line about it}."""
        machine.succeed("systemctl start sharedbox-health-check.service")
        rows = json.loads(machine.succeed("cat /var/lib/sharedbox/problems/list.json"))["problems"]
        out = {p["kind"]: p["lines"][-1][1] for p in rows if not p.get("closed")}
        print(json.dumps(out, indent=1))
        return out

    def fill():
        """The disk, by ada, to the last block. Not by root, who may use ext4's last 5%. Taken, not written: the test needs no
        gigabytes of real writes for it. ext4 gives a little back once the last writes have settled: that goes too."""
        left = int(machine.succeed("df --output=avail -B1M / | tail -1")) - 20
        machine.succeed(f"su - ada -c 'mkdir -p ~/render && fallocate -l {left}M ~/render/frames'")
        for _ in range(6):
            machine.execute("su - ada -c 'cat /dev/zero >> ~/render/rest'; sync")
        assert int(machine.succeed("df --output=avail / | tail -1")) < 16, machine.succeed("df /")

    def long_ago(path, *keys):
        """What a file says began at these times began 15 minutes earlier: the test doesn't wait for it."""
        machine.succeed(f"""python3 - <<'P'
    import json
    d = json.load(open("{path}"))
    def shift(x):
        if isinstance(x, dict):
            return {{k: v - 900 if k in {keys!r} else shift(v) for k, v in x.items()}}
        # a waiting thread: only one that was seen the same at both looks
        return [*x[:3], x[3] - 900] if isinstance(x, list) and len(x) == 4 and x[3] < d["ts"] else x
    json.dump(shift(d), open("{path}", "w"))
    P""")

    machine.wait_for_unit("treehouse-setup.service", timeout=900)
    machine.wait_for_unit("sharedbox-web.service")
    machine.succeed("mkfs.ext4 -q -U ${uuid} /dev/vdb && udevadm settle && systemctl start data.mount")

    with subtest("it doesn't sleep"):
        print(machine.succeed("cat /etc/treehouse/machine.json"))
        machine.fail("systemctl suspend")
        machine.succeed("systemctl is-enabled sleep.target | grep -q masked || test $(systemctl show -p LoadState --value sleep.target) = masked")
        get = "busctl get-property org.freedesktop.login1 /org/freedesktop/login1 org.freedesktop.login1.Manager"
        machine.succeed(f"{get} HandleLidSwitch | grep -q ignore && {get} HandlePowerKey | grep -q poweroff")

    with subtest("the reserve is made once there has been room for ten minutes"):
        machine.wait_until_succeeds(f"{HEALTH} sample; grep -q room_since /var/lib/sharedbox/disk-reserve.json", timeout=60)
        long_ago("/var/lib/sharedbox/disk-reserve.json", "room_since")
        machine.succeed(f"{HEALTH} sample")
        size = int(machine.succeed(f"stat -c %b {RESERVE}")) * 512
        assert reserve()["state"] == "kept" and 200 << 20 < size < 300 << 20, (reserve(), size)

    with subtest("a friend's T3, and a disk that another account fills"):
        machine.succeed("ssh-keygen -q -t ed25519 -N \"\" -C bob -f /root/bob && sharedbox-admin add bob --key \"$(cat /root/bob.pub)\" >&2")
        machine.wait_until_succeeds("systemctl is-active user@$(id -u bob).service")
        print(machine.succeed("su - bob -c 'box t3 start' 2>&1"))
        port = machine.succeed("sed -n 's/^ListenStream=.*://p' /home/bob/.config/systemd/user/sb-t3.socket").strip()
        url = f"curl -s -o /dev/null -m 30 -w '%{{http_code}}' http://100.64.0.1:{port}"
        machine.wait_until_succeeds(f"{url}/save | grep -q 200", timeout=120)
        machine.succeed("systemctl stop sharedbox-health-sample.timer")   # first without it: what a full disk does
        fill()
        print(machine.succeed("df -h /"))
        code = machine.succeed(f"for i in 1 2 3 4 5; do {url}/save; echo; done").split()
        assert code[-1] == "507", code
        machine.succeed(f"{url}/ | grep -q 200")            # it runs, it just can't save
        ctl = "systemctl --user -M bob@"
        machine.execute(f"{ctl} restart sb-t3.service")     # the nightly restart, or waking up
        machine.fail(f"{ctl} is-active sb-t3.service")
        # everybody else gets on: sign-ins, the dashboard
        machine.succeed("su - bob -c 'box status' >&2")
        machine.succeed("curl -fsS -o /dev/null http://100.64.0.1:8090/")

    with subtest("the timer lets the reserve go; that T3 is back by itself; the list says what grew"):
        t0 = time.time()
        machine.succeed("systemctl start sharedbox-health-sample.timer")
        machine.wait_until_fails(f"test -e {RESERVE}", timeout=180)
        print(f"let go after {time.time() - t0:.0f} s;", reserve())
        machine.wait_until_succeeds(f"{url}/save | grep -q 200", timeout=180)
        print(f"T3 saves again after {time.time() - t0:.0f} s")
        machine.wait_until_succeeds("grep -q render /var/lib/sharedbox/problems/list.json", timeout=300)
        full = problems()["disk-full"]
        assert "ada's ~/render" in full and "T3 can't save" in full, full
        machine.wait_until_succeeds("test $(systemctl show -p ActiveState --value sharedbox-disk-freed.service) = inactive", timeout=600)
        print(machine.succeed("journalctl -u sharedbox-disk-freed -u sharedbox-janitor -o cat --no-pager | tail -30"))
        machine.succeed("test -e /home/ada/render/frames")   # somebody's files are never what is cleaned up

    with subtest("with room again it is held back again"):
        machine.succeed("rm /home/ada/render/*")
        machine.succeed(f"{HEALTH} sample")
        assert reserve()["state"] == "freed" and reserve()["room_since"], reserve()
        long_ago("/var/lib/sharedbox/disk-reserve.json", "room_since")
        machine.succeed(f"{HEALTH} sample && test -e {RESERVE}")
        assert "disk-full" not in problems()

    with subtest("a data drive that isn't mounted"):
        machine.succeed("systemctl stop data.mount && touch /data/on-the-main-disk")
        text = problems()["drive-missing"]
        assert "/data" in text and "plugged in" in text and "some already has" in text, text
        machine.succeed("rm /data/on-the-main-disk && systemctl start data.mount")
        assert "drive-missing" not in problems()

    with subtest("a program stuck on a drive that doesn't answer; a busy one isn't"):
        machine.succeed("dmsetup create slow --table \"0 $(blockdev --getsz /dev/vdc) linear /dev/vdc 0\" && dmsetup suspend slow")
        machine.succeed("systemd-run --unit stuck dd if=/dev/mapper/slow of=/dev/null bs=4k count=1 iflag=direct")
        machine.succeed("systemd-run --unit busy sh -c 'while :; do dd if=/dev/vdc of=/dev/null bs=4k iflag=direct; done'")
        STUCK = "/var/lib/sharedbox/health/stuck.json"
        for _ in range(2):   # two looks: it waits, and wasn't woken in between
            machine.succeed(f"rm -f {STUCK}.old; test ! -e {STUCK} || python3 -c 'import json; p=\"{STUCK}\"; d=json.load(open(p)); d[\"ts\"] -= 400; json.dump(d, open(p, \"w\"))'")
            machine.succeed(f"{HEALTH} sample")
            time.sleep(2)
        long_ago(STUCK)
        machine.succeed(f"cat {STUCK} >&2")
        text = problems()["stuck"]
        assert "coreutils (root)" in text and "dd (root)" not in text, text   # the busy one is waiting at every look too
        machine.succeed("systemctl stop busy; dmsetup resume slow")
        machine.wait_until_fails("systemctl is-active stuck")
        machine.succeed(f"python3 -c 'import json; p=\"{STUCK}\"; d=json.load(open(p)); d[\"ts\"] -= 400; json.dump(d, open(p, \"w\"))'; {HEALTH} sample")
        assert "stuck" not in problems()

    with subtest("full for so long that systemd gave up on that T3: it is back once there is room"):
        machine.succeed("cd /usr/lib/sharedbox && python3 -c 'import sbcommon as s; s.set_config({\"DISK_RESERVE\": \"off\"})'")
        machine.succeed(f"{HEALTH} sample && test ! -e {RESERVE}")
        fill()
        machine.execute(f"{ctl} restart sb-t3.service")
        for _ in range(40):   # its app keeps trying to connect, as apps do
            machine.fail(f"{url}/ | grep -q 200")
            time.sleep(5)
        print(machine.execute(f"{ctl} status --no-pager sb-t3.socket sb-t3-proxy.service sb-t3.service")[1])
        machine.succeed("journalctl --no-pager -o cat | grep -q 'sb-t3.service: Start request repeated too quickly'")
        machine.succeed("rm /home/ada/render/*")
        machine.succeed("systemctl start sharedbox-tick.service")   # every 10 minutes
        machine.wait_until_succeeds(f"{url}/save | grep -q 200", timeout=120)

    with subtest("the power button turns it off cleanly"):
        machine.send_monitor_command("system_powerdown")
        machine.wait_for_shutdown()
  '';
}
