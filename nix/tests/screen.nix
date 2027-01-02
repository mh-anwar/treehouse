{ self, pkgs, lib }:
# `box screen` and `box check` with what is installed, on a machine without Tailscale: two accounts, each with a screen.
# Nothing of one's screen opens to the other, it stays in its agent's control group and ends with it, and the check after an
# update tries things as each account and puts what fails on the list of problems.
pkgs.testers.runNixOSTest {
  name = "treehouse-screen";
  nodes.machine = { pkgs, ... }: {
    imports = [ self.nixosModules.default ];
    virtualisation = { cores = 4; memorySize = 6144; diskSize = 8192; };
    networking.hostName = "birchbox";
    # the /usr/bin of a real machine, which the PATH of an agent depends on (see treehouseModule in vm.nix)
    fileSystems = lib.mkVMOverride {
      "/usr/bin".options = lib.mkOverride 9 [ "bind-mount=/bin" "fallback-path=/run/treehouse-bin" "nofail" ];
    };
    boot.loader.grub.enable = false;
    services.treehouse = {
      enable = true;
      owner = "ada";
      devbox.profile = "minimal";       # `full` brings the two packages below, and 3 GB this test doesn't need
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      settings = { MAIL_TO = "ada@example.net"; AUTO_UPDATE = "0"; PROBLEM_AGENT = "on"; };
    };
    environment.systemPackages = with pkgs; [ tigervnc jwm xterm xdpyinfo socat ];
    fonts.packages = [ pkgs.dejavu_fonts ];
    users.users = lib.genAttrs [ "bob" "carol" ] (n: { isNormalUser = true; uid = if n == "bob" then 2000 else 2001; });
    services.smartd.enable = lib.mkForce false;
  };
  testScript = ''
    import json
    start_all()
    machine.wait_for_unit("treehouse-setup.service", timeout=600)
    machine.succeed("loginctl enable-linger ada bob carol")
    for uid in (2000, 2001):
        machine.wait_for_unit(f"user@{uid}.service")

    def agent(user):
        """A stand-in for an agent session: a program called claude in a control group of its own, that runs what is written to
        it. KillMode=process: systemd ends only the agent, as with T3's sessions, so the rest has to end by itself."""
        machine.succeed(f"install -d -o {user} /tmp/{user} && cp ${pkgs.bash}/bin/bash /tmp/{user}/claude && mkfifo -m 666 /tmp/{user}/in")
        machine.succeed(f"systemd-run --uid={user} --unit=agent-{user} -p KillMode=process -p Environment=HOME=/home/{user} "
                        f"-p Environment=XDG_RUNTIME_DIR=/run/user/$(id -u {user}) -p WorkingDirectory=/home/{user} "
                        f"/tmp/{user}/claude -l -c 'while :; do read -r line < /tmp/{user}/in; eval \"$line\"; :; done'")

    def box(user, args, ok=True):
        machine.succeed(f"rm -f /tmp/{user}/out /tmp/{user}/rc")
        machine.succeed(f"echo 'box screen {args} --json > /tmp/{user}/out 2>/tmp/{user}/err; echo $? > /tmp/{user}/rc' > /tmp/{user}/in")
        machine.wait_until_succeeds(f"test -s /tmp/{user}/rc", timeout=120)
        out = machine.succeed(f"cat /tmp/{user}/out")
        rc = int(machine.succeed(f"cat /tmp/{user}/rc"))
        print(user, args, rc, out, machine.succeed(f"cat /tmp/{user}/err"))
        assert (rc == 0) == ok, (rc, out)
        return json.loads(out)

    agent("bob")
    agent("carol")
    # The tick after the start tries each account's tools (the last part here starts it itself), and its browser check
    # listens on a port for a moment: not while the ports are compared.
    machine.succeed("systemctl stop sharedbox-tick.timer")
    machine.wait_until_fails("systemctl is-active sharedbox-tick.service | grep -E '^(active|activating)'", timeout=300)
    machine.succeed("ss -Hltnu | awk '{print $1, $5}' | sort > /tmp/before")

    with subtest("each account gets a screen, on a number of its own, without Tailscale"):
        def run(user):
            # --json belongs to `box screen`, so it stands before the program
            machine.succeed(f"rm -f /tmp/{user}/out /tmp/{user}/rc")
            machine.succeed(f"echo 'box screen run --json -- xterm > /tmp/{user}/out 2>&1; echo $? > /tmp/{user}/rc' > /tmp/{user}/in")
            machine.wait_until_succeeds(f"test -s /tmp/{user}/rc", timeout=120)
            r = json.loads(machine.succeed(f"cat /tmp/{user}/out"))
            print(r)
            assert r["started"] and not r["empty"] and r["windows"], r
        run("bob")
        run("carol")
        shown = {u: box(u, "status") for u in ("bob", "carol")}
        assert shown["bob"]["display"] != shown["carol"]["display"], shown
        assert shown["bob"]["memory_mb"] < 150, shown
        machine.succeed("ss -Hltnu | awk '{print $1, $5}' | sort > /tmp/after && diff /tmp/before /tmp/after")

    d = shown["bob"]["display"]
    folder = "/run/user/2000/treehouse-screens"
    with subtest("another account can't open it: no key, no socket, no picture"):
        machine.succeed(f"ls /tmp/.X11-unix/X{d[1:]}")
        out = machine.fail(f"su - carol -c 'xdpyinfo -display {d}' 2>&1")
        assert "uthoriz" in out or "unable to open" in out, out
        machine.succeed(f"su - bob -c 'XAUTHORITY=$(echo {folder}/*/xauth) xdpyinfo -display {d}' >/dev/null")
        sock = machine.succeed(f"echo {folder}/*/view.sock").strip()
        machine.succeed(f"test $(stat -c %a {sock}) = 600 && test $(stat -c %a $(dirname {sock})) = 700")
        for s in ("view.sock", "ctl.sock"):
            machine.fail(f"su - carol -c 'socat -u UNIX-CONNECT:{sock.replace('view.sock', s)} -'")
        shot = box("bob", "shot")
        machine.succeed(f"file {shot['path']} | grep -q 'PNG image data, 1280 x 800'")
        machine.fail(f"su - carol -c 'cat {shot['path']}'")
        machine.copy_from_machine(shot["path"])

    with subtest("the viewer listens on this machine only, and shows another account nothing"):
        link = box("bob", "view")
        machine.succeed("ss -Hltnu | awk '{print $1, $5}' | sort > /tmp/after; diff /tmp/before /tmp/after > /tmp/new || true; cat /tmp/new >&2; "
                        "test $(grep -c '^>' /tmp/new) = 1 && grep -q '^> tcp 127.0.0.1:' /tmp/new")
        url, key = link["url"].split("#k=")
        machine.succeed(f"su - carol -c 'curl -sf {url}' | grep 'Take over' >/dev/null")
        assert machine.succeed(f"su - carol -c 'curl -s -o /dev/null -w %{{http_code}} -d guess {url}key'") == "403"
        assert machine.succeed(f"su - bob -c 'curl -s -o /dev/null -w %{{http_code}} -d {key} {url}key'") == "200"
        assert machine.succeed(f"su - bob -c 'curl -s -o /dev/null -w %{{http_code}} -d {key} {url}key'") == "403", "a link works once"

    with subtest("it is in the agent's own control group, and ends with the agent"):
        group = machine.succeed("cat /proc/$(systemctl show -P MainPID agent-bob)/cgroup")
        for p in ("[X]vnc :", "[j]wm -f", "[x]term"):
            assert machine.succeed(f"cat /proc/$(pgrep -o -u bob -f '{p}')/cgroup") == group, p
        machine.succeed("kill -9 $(systemctl show -P MainPID agent-bob)")
        machine.wait_until_fails("pgrep -u bob -f '[X]vnc :|[j]wm -f|[x]term'", timeout=20)
        machine.succeed(f"test -z \"$(ls {folder})\" && test ! -e /tmp/.X11-unix/X{d[1:]} && pgrep -u carol -f '[X]vnc :'")
    machine.succeed("systemctl stop agent-carol")

    with subtest("after an update every account's tools are tried, and what fails is on the list"):
        state = "/var/lib/sharedbox/agent-check.json"

        def tick():
            machine.succeed(f"rm -f {state}; systemctl start --no-block sharedbox-tick.service")
            machine.wait_until_succeeds(f"systemctl start sharedbox-tick.service; jq -e '.accounts.ada' {state}", timeout=900)
            got = json.loads(machine.succeed(f"cat {state}"))["accounts"]["ada"]
            print(got)
            assert "error" not in got, got
            return {r["name"]: r for r in got["results"]}
        r = tick()
        assert all(r[n]["state"] == "ok" for n in ("node", "browser", "screen")), r
        assert r["t3"]["state"] == "not-tried", r
        assert not [x for x in r.values() if x["state"] == "failed"], r
        machine.succeed("install -d -o ada /home/ada/.local /home/ada/.local/bin && "
                        "printf '#!/bin/sh\\nexit 1\\n' > /home/ada/.local/bin/chromium && chmod 755 /home/ada/.local/bin/chromium")
        assert tick()["browser"]["state"] == "failed"
        machine.succeed("systemctl start sharedbox-health-check.service")
        kinds = json.loads(machine.succeed("jq -c '[.problems[] | select(.closed | not) | .kind]' /var/lib/sharedbox/problems/list.json"))
        assert kinds.count("agent-view") == 2, kinds         # the browser, and the private screen that needs one
        machine.succeed("rm /home/ada/.local/bin/chromium")
        tick()
        machine.succeed("systemctl start sharedbox-health-check.service")
        machine.fail("jq -e '.problems[] | select(.kind == \"agent-view\" and (.closed | not))' /var/lib/sharedbox/problems/list.json")
  '';
}
