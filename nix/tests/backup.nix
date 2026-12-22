{ self, pkgs, lib }:
# Automatic backups between two linked machines (lib/sharedbox-backup, lib/sbbackupauto.py), with the real federation
# and restic: only oakbox has a second drive. A configuration from before the setting stays as it was; a drive without
# room is refused; then both ends set themselves up, back up, and test-restore; a damaged repository fails that test.
let
  machine = name: { pkgs, ... }: let ip = if name == "birchbox" then "100.64.0.1" else "100.64.0.2"; in {
    imports = [ self.nixosModules.default ];
    virtualisation = {
      cores = 2; memorySize = 2048;
      diskSize = 32768;   # sparse, like the second drive: rooms and margins are counted in tens of GB
    } // lib.optionalAttrs (name == "oakbox") {
      emptyDiskImages = [ 40960 ];
      fileSystems."/mnt/backup" = { device = "/dev/vdb"; fsType = "ext4"; autoFormat = true; };
    };
    networking.hostName = name;
    # Tailscale's address range, on the test network; `tailscale ip -4` answers with it
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [
      { address = ip; prefixLength = 24; }
    ];
    networking.firewall.trustedInterfaces = [ "eth1" ];
    environment.systemPackages = [ (lib.hiPrio (pkgs.writeShellScriptBin "tailscale" ''[ "$1" != ip ] || echo ${ip}'')) ];
    # what sharedbox-tools would download
    systemd.tmpfiles.rules = [ "L+ /usr/local/bin/rest-server - - - - ${pkgs.restic-rest-server}/bin/rest-server" ];
    boot.loader.grub.enable = false;
    services.treehouse = {
      enable = true;
      owner = "ada";
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      settings = {
        BOXES = "birchbox=100.64.0.1 oakbox=100.64.0.2";
        WEB_BIND = ip; ADMIN_USERS = "ada"; MAIL_TO = "ada@example.net"; AUTO_UPDATE = "0";
        BOX_ROLE = if name == "birchbox" then "primary" else "secondary";
      };
    };
    services.smartd.enable = lib.mkForce false;
  };
  # a database like T3's, kept open by a program that writes to it all the time
  writer = pkgs.writeText "writer.py" ''
    import os, sqlite3, time
    os.makedirs(os.path.expanduser("~/.t3/userdata"), exist_ok=True)
    con = sqlite3.connect(os.path.expanduser("~/.t3/userdata/statev2.sqlite"))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA wal_autocheckpoint=0")
    con.execute("CREATE TABLE IF NOT EXISTS t (a INTEGER, b TEXT)")
    while True:
        con.execute("INSERT INTO t VALUES (?, ?)", (time.time_ns(), "x" * 200))
        con.commit()
        time.sleep(0.05)
  '';
in
pkgs.testers.runNixOSTest {
  name = "treehouse-backup";
  nodes = { birchbox = machine "birchbox"; oakbox = machine "oakbox"; };
  testScript = ''
    import json
    start_all()
    both = [birchbox, oakbox]
    CONF = "/etc/sharedbox/sharedbox.conf"
    BACKUP = "/usr/lib/sharedbox/sharedbox-backup"
    KEPT = "/mnt/backup/treehouse-backups"
    for m in both:
        m.wait_for_unit("treehouse-setup.service", timeout=600)
        m.wait_for_unit("sharedbox-web.service")

    def state(m):
        return json.loads(m.succeed(f"{BACKUP} status --json"))

    def run(m):
        # the hourly service itself, with its own sandbox and environment
        m.execute("systemctl start sharedbox-backup.service")
        print(m.succeed("journalctl -u sharedbox-backup.service -n 15 --no-pager -o cat"))
        return state(m)

    with subtest("a new install starts with automatic backups on"):
        for m in both:
            m.succeed(f"grep -qx BACKUP_AUTO=on {CONF}", "systemctl is-active sharedbox-backup.timer")
            m.succeed("systemctl stop sharedbox-backup.timer")   # this test decides when

    with subtest("a configuration from before the setting stays as it was after an update"):
        for m in both:
            m.succeed(f"sed -i /^BACKUP_AUTO=/d {CONF}", f"cp {CONF} /root/before.conf")
            m.succeed("systemctl restart treehouse-setup.service")
            m.succeed(f"cmp {CONF} /root/before.conf")
            m.fail("systemctl is-active sharedbox-backup.timer")
        for _ in range(2):
            for m in both:
                m.succeed("/usr/local/sbin/sharedbox-admin fed-sync >&2")
        for m in both:
            st = run(m)
            assert not st["on"] and st["line"] == "Backups: off" and not st["notes"], st
            m.succeed(f"cmp {CONF} /root/before.conf")
        oakbox.fail(f"ls {KEPT}")

    birchbox.succeed("install -d -o ada /home/ada/work && for i in $(seq 40); do head -c 50000 /dev/urandom > /home/ada/work/f$i; done && chown -R ada /home/ada/work")
    birchbox.succeed("systemd-run --unit t3-like --uid ada -E HOME=/home/ada ${pkgs.python3}/bin/python3 ${writer}")
    birchbox.wait_for_file("/home/ada/.t3/userdata/statev2.sqlite-wal")

    with subtest("a drive without room is refused, and says so once"):
        oakbox.succeed("fallocate -l 30G /mnt/backup/films")
        for m in both:   # the setting alone: the command below also starts a backup
            m.succeed(f"echo BACKUP_AUTO=on >> {CONF}")
        st = run(birchbox)
        print(st)
        assert not st["on"] and "nearly full" in " ".join(st["notes"]) and not st.get("error"), st
        assert not run(oakbox)["on"]
        oakbox.fail(f"ls {KEPT}")
        oakbox.succeed("rm /mnt/backup/films")

    with subtest("one command turns it on on both machines; both ends set themselves up"):
        for m in both:
            m.succeed(f"sed -i /^BACKUP_AUTO=/d {CONF}")
        print(birchbox.succeed("su - ada -c 'box backup auto on --all' 2>&1"))
        for m in both:
            m.succeed(f"grep -qx BACKUP_AUTO=on {CONF}", "systemctl is-active sharedbox-backup.timer", "systemctl stop sharedbox-backup.timer")
            m.wait_until_succeeds("! systemctl is-active sharedbox-backup.service && ! systemctl is-failed sharedbox-backup.service", timeout=300)
        run(oakbox)
        run(birchbox)
        st, own = state(birchbox), state(oakbox)
        print(st, own)
        assert st["repo"] == "rest:http://100.64.0.2:8484/birchbox/" and st["last_ok"] and st["remote_last"], st
        assert own["repo"] == f"{KEPT}/own-oakbox" and own["last_ok"], own
        oakbox.succeed("systemctl is-active sharedbox-backup-serve.service")
        print(birchbox.succeed("su - ada -c 'box backup'"))

    with subtest("the first test restore passed, T3's database included"):
        assert st["test"]["ok"] and st["test"]["t3"] and st["test"]["files"] >= 10, st["test"]
        assert own["test"]["ok"], own["test"]
        birchbox.succeed(f"{BACKUP} test >&2")
        birchbox.fail("ls /var/cache/sharedbox-backup-test")

    with subtest("the password of oakbox's own drive is also on birchbox, for root only, and opens it"):
        assert own["pass"]["on"] == ["birchbox"], own
        birchbox.fail("su - ada -c 'cat /etc/sharedbox/backup-kept/oakbox.json'")
        pw = birchbox.succeed("jq -r .passwords[0].password /etc/sharedbox/backup-kept/oakbox.json").strip()
        oakbox.succeed(f"RESTIC_PASSWORD={pw} restic -r {KEPT}/own-oakbox --no-cache snapshots >&2")

    with subtest("a drive that fills up later stops the backups before it is full"):
        oakbox.succeed("fallocate -l 30G /mnt/backup/films")
        st = run(birchbox)
        assert "no room left at oakbox" in st["error"], st
        oakbox.succeed("rm /mnt/backup/films")
        assert not run(birchbox).get("error")

    with subtest("a damaged repository fails the test restore"):
        # all of its data: a sample can miss damage to a single file
        oakbox.succeed(f"find {KEPT}/machines/birchbox/data -type f | while read -r f; do "
            "head -c $(stat -c %s \"$f\") /dev/zero | dd of=\"$f\" conv=notrunc status=none; done")
        rc, out = birchbox.execute(f"{BACKUP} test")
        print(out)
        st = state(birchbox)
        assert rc != 0 and st["test"]["ok"] is False and "failed" in st["line"], (out, st)
        birchbox.fail("ls /var/cache/sharedbox-backup-test")

    with subtest("off again: nothing more is sent, what was made stays"):
        print(birchbox.succeed("su - ada -c 'box backup auto off' 2>&1"))
        st = run(birchbox)
        assert not st["on"] and st["line"] == "Backups: off" and not st["notes"], st
        birchbox.fail("systemctl is-active sharedbox-backup.timer")
        oakbox.succeed(f"ls {KEPT}/machines/birchbox/snapshots | grep .")
  '';
}
