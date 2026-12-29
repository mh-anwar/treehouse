{ self, pkgs, lib }:
# A second drive on one real treehouse machine (lib/sbdrives.py): idle folders of two accounts move from /tmp to it and their
# paths go on working, old ones go again, and a drive that stops answering while it is mounted holds up nothing else.
let
  uuid = "0f0f0f0f-1111-4222-8333-555555555555";
in
pkgs.testers.runNixOSTest {
  name = "treehouse-drives";
  nodes.machine = { pkgs, ... }: {
    imports = [ self.nixosModules.default ];
    virtualisation = {
      cores = 2; memorySize = 2048;
      diskSize = 12288;
      emptyDiskImages = [ 32768 ];   # sparse: a tenth of a drive, at least 10 GB, always stays free
      fileSystems."/data" = { device = "/dev/disk/by-uuid/${uuid}"; fsType = "ext4"; options = [ "nofail" "x-systemd.device-timeout=5s" "noatime" ]; };
    };
    networking.hostName = "birchbox";
    environment.systemPackages = [ pkgs.lvm2 ];
    boot.loader.grub.enable = false;
    services.timesyncd.enable = lib.mkForce false;   # the test sets the clock
    services.treehouse = {
      enable = true;
      owner = "ada";
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      dataDisks = [ { mountPoint = "/data"; inherit uuid; } ];
      settings = { ADMIN_USERS = "ada"; AUTO_UPDATE = "0"; PROBLEM_AGENT = "on"; };
    };
    services.smartd.enable = lib.mkForce false;
  };
  testScript = ''
    import json, time

    def look():
        t = time.time()
        machine.succeed("systemctl start sharedbox-drives.service", timeout=600)
        print(machine.succeed("journalctl -u sharedbox-drives -o cat --no-pager | tail -8; su - ada -c 'box drives'"))
        return time.time() - t

    machine.wait_for_unit("treehouse-setup.service", timeout=900)
    # through device-mapper, so that the drive can be made to stop answering
    machine.succeed("dmsetup create second --table \"0 $(blockdev --getsz /dev/vdb) linear /dev/vdb 0\"")
    machine.succeed("mkfs.ext4 -q -U ${uuid} /dev/mapper/second && udevadm settle && systemctl start data.mount")
    machine.succeed("systemctl is-active sharedbox-drives.timer && systemctl stop sharedbox-drives.timer sharedbox-janitor.timer")
    machine.succeed("ssh-keygen -q -t ed25519 -N \"\" -C bob -f /root/bob && sharedbox-admin add bob --key \"$(cat /root/bob.pub)\" >&2")

    with subtest("with room on the system's disk nothing moves"):
        for who in ("ada", "bob"):
            machine.succeed(f"su - {who} -c 'mkdir -p /tmp/{who}-work/sub && head -c 150M /dev/urandom > /tmp/{who}-work/sub/big && chmod 700 /tmp/{who}-work'")
        # each as its own account: in /tmp the kernel lets nobody else follow somebody's link, not even root
        sums = [machine.succeed(f"su - {who} -c 'sha256sum /tmp/{who}-work/sub/big'") for who in ("ada", "bob")]
        machine.succeed("date -s '+7 hours'")
        look()
        machine.fail("test -L /tmp/ada-work")
        machine.succeed("su - ada -c 'box drives' | grep -q 'Used for idle temporary files'", "su - ada -c 'box drives' | grep -q 'The system and everyone'")

    with subtest("with little room the idle ones do, each account's to a folder of its own"):
        left = int(machine.succeed("df --output=avail -BM / | tail -1").strip().rstrip("M"))
        machine.succeed(f"fallocate -l {left - 3000}M /home/ada/video && chown ada /home/ada/video")
        machine.succeed("su - ada -c 'mkdir /tmp/in-use && head -c 150M /dev/zero > /tmp/in-use/x'")
        look()
        machine.succeed("test -L /tmp/ada-work && test -L /tmp/bob-work && test -d /tmp/in-use && test ! -L /tmp/in-use")
        assert [machine.succeed(f"su - {who} -c 'sha256sum /tmp/{who}-work/sub/big'") for who in ("ada", "bob")] == sums
        machine.succeed("su - ada -c 'box drives' | grep -q '300 MB of it in idle temporary files'")
        machine.succeed("su - bob -c 'echo more > /tmp/bob-work/sub/new && cat /tmp/bob-work/sub/new'")
        machine.fail("su - ada -c 'ls /tmp/bob-work/'")
        machine.fail("su - bob -c 'touch /data/treehouse-idle/x'")
        machine.succeed("systemctl start sharedbox-janitor.service", timeout=900)
        machine.succeed("test -L /tmp/ada-work")

    with subtest("two weeks later they go; a link somebody moved home gets its files"):
        machine.succeed("su - bob -c 'mv /tmp/bob-work ~/mine'")
        machine.succeed("rm /home/ada/video; date -s '+15 days'")
        look()
        machine.fail("test -L /tmp/ada-work")
        machine.succeed("test ! -L /home/bob/mine && test -f /home/bob/mine/sub/big && grep -q more /home/bob/mine/sub/new")
        # The formerly busy folder is now 15 days idle and may itself have moved.
        machine.succeed("su - ada -c 'test -s /tmp/in-use/x'")
        assert machine.succeed("find /data/treehouse-idle -type f ! -name x").strip() == ""

    with subtest("a drive that stops answering"):
        machine.succeed("dmsetup suspend --noflush --nolockfs second")
        took = look()
        assert took < 300, took
        machine.succeed("su - ada -c 'box drives' | grep -q 'stopped answering'")
        assert look() < 60          # it isn't tried again
        machine.succeed("systemctl start sharedbox-janitor.service", timeout=900)
        machine.succeed("systemctl start sharedbox-health-check.service", timeout=600)
        rows = json.loads(machine.succeed("cat /var/lib/sharedbox/problems/list.json"))["problems"]
        kinds = {p["kind"]: p["lines"][-1][1] for p in rows if not p.get("closed")}
        print(json.dumps(kinds, indent=1))
        assert "stopped answering" in kinds["drive-trouble"], kinds
        assert "services" not in kinds and "unit" not in kinds, kinds
        machine.succeed("su - ada -c 'mkdir /tmp/new && ls /tmp && box status' >&2", timeout=60)
        machine.succeed("dmsetup resume second")
  '';
}
