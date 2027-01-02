{ self, pkgs, lib }:
# An agent's workspace on another machine survives power cuts (lib/sbworkspace.py). Two real treehouse machines: birchbox
# has the project, oakbox rehearses it and takes its agents. The project's "database" is a server on a port of its own.
# T3 isn't in the test: a checkout made by hand stands in for the one it makes.
let
  ips = { birchbox = "100.64.0.1"; oakbox = "100.64.0.2"; };
  key = pkgs.runCommand "test-key" { nativeBuildInputs = [ pkgs.openssh ]; } ''
    mkdir $out; ssh-keygen -q -t ed25519 -N "" -C test -f $out/id
  '';
  db = pkgs.writeScript "db" ''
    #!/usr/bin/env bash
    port=$((7000 + $2))
    case $1 in
    up)
      if [ -e "$HOME/slow" ]; then sleep 600; fi
      systemctl --user is-active -q shopdb-$2 || systemd-run --user -q --collect --unit=shopdb-$2 python3 -m http.server $port
      for i in $(seq 50); do python3 -c "import socket; socket.create_connection(('127.0.0.1', $port))" 2>/dev/null && exit 0; sleep 0.2; done
      exit 1 ;;
    down) systemctl --user stop shopdb-$2 || true ;;
    env) systemctl --user is-active -q shopdb-$2 && echo "export DB_URL=http://127.0.0.1:$port" ;;
    esac
  '';
  recipe = pkgs.writeText "workspace.toml" ''
    base = "dev"
    slots = 3
    memory_gb = 0.3
    up = "scripts/db up $SLOT"
    env = "scripts/db env $SLOT"
    down = "scripts/db down $SLOT"
    check = "python3 -c 'import os, urllib.request; urllib.request.urlopen(os.environ[\"DB_URL\"])'"
  '';
  machine = name: { pkgs, ... }: {
    imports = [ self.nixosModules.default ];
    virtualisation = { cores = 2; memorySize = 4096; diskSize = 30 * 1024; };
    networking.hostName = name;
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [ { address = ips.${name}; prefixLength = 24; } ];
    networking.firewall.trustedInterfaces = [ "eth1" ];
    boot.loader.grub.enable = false;
    environment.systemPackages = [ pkgs.git pkgs.python3 ];
    services.treehouse = {
      enable = true;
      owner = "ada";
      ownerKeys = [ (lib.fileContents "${key}/id.pub") ];
      devbox.enable = false;
      recovery.enable = false;
      rescue.enable = false;
      memory.swapSizeGB = 0;
      settings = {
        BOXES = "birchbox=${ips.birchbox} oakbox=${ips.oakbox}";
        WEB_BIND = ips.${name}; ADMIN_USERS = "ada"; AUTO_UPDATE = "0"; WORKSPACES = "1";
        BOX_ROLE = if name == "birchbox" then "primary" else "secondary";
      };
    };
    services.smartd.enable = lib.mkForce false;
  };
in
pkgs.testers.runNixOSTest {
  name = "treehouse-workspaces";
  nodes = lib.genAttrs [ "birchbox" "oakbox" ] machine;
  testScript = ''
    import json
    import shlex

    boxes = [birchbox, oakbox]
    IP = {birchbox: "${ips.birchbox}", oakbox: "${ips.oakbox}"}
    SSH = "ssh -o BatchMode=yes -o ConnectTimeout=5 -o StrictHostKeyChecking=accept-new"

    def ada(m, cmd, ok=True):
        """As the owner in a real login, with the user services a shell over SSH has."""
        full = f"su - ada -c {shlex.quote(f'{SSH} ada@{IP[m]} {shlex.quote(cmd)}')}"
        return m.succeed(full, timeout=900) if ok else m.fail(full)

    def up(m):
        m.wait_for_unit("treehouse-setup.service", timeout=900)
        m.wait_for_unit("sharedbox-web.service")
        m.wait_for_unit("sshd.service")

    def live():
        return {r["id"]: r for r in json.loads(ada(oakbox, "box workspace --json"))["live"]}

    def at_home(ref_or_text):
        return f"su - ada -c {shlex.quote(ref_or_text)}"

    def go(name):
        """The hook moved a start; T3 makes the checkout."""
        birchbox.succeed("su - ada -c 'echo \"{\\\"root\\\": \\\"/home/ada/shop\\\", \\\"tree\\\": \\\"/home/ada/shop\\\", \\\"sha\\\": \\\"\\\"}\" > go.json; "
                         "box _workspace-go oakbox < go.json > go.log 2>&1 &' >&2")
        ada(oakbox, f"git -C shop worktree add -q -b {name} ~/trees/{name} dev")

    start_all()
    for m in boxes:
        up(m)
        m.succeed("install -d -m 700 -o ada -g users /home/ada/.ssh && install -m 600 -o ada -g users ${key}/id /home/ada/.ssh/id_ed25519")
        m.succeed("su - ada -c 'git config --global user.name ada; git config --global user.email ada@example.net; mkdir -p trees .t3/userdata; "
                  "python3 -c \"import sqlite3; sqlite3.connect(\\\".t3/userdata/statev2.sqlite\\\").execute(\\\"create table projection_projects "
                  "(project_id, workspace_root, deleted_at, archived_at)\\\")\"'")
        ada(m, "mkdir -p .local/bin && printf '#!/bin/sh\nexit 0\n' > .local/bin/t3 && chmod +x .local/bin/t3")      # `t3 project add`
    birchbox.succeed("su - ada -c 'git init -q --bare origin.git; git init -q -b dev shop; cd shop; mkdir -p scripts .treehouse; cp ${db} scripts/db; "
                     "cp ${recipe} .treehouse/workspace.toml; echo one > app.txt; git add -A; git commit -qm first; "
                     "git remote add origin ada@${ips.birchbox}:origin.git; git push -q origin dev' >&2")

    with subtest("oakbox rehearses the project once it's calm"):
        birchbox.wait_until_succeeds("su - ada -c 'cd shop && box workspace prepare oakbox' >&2", timeout=900)
        oakbox.fail("ss -ltn | grep -q ':700'")

    with subtest("an agent's workspace is ready, and its work comes home by itself"):
        go("cart")
        ada(oakbox, "cd trees/cart && box workspace env | grep -q DB_URL=http://127.0.0.1:7001")
        ada(oakbox, "cd trees/cart && echo two > app.txt && git commit -qam cart && echo half > half.txt")
        ref = "refs/treehouse/away/oakbox/cart"
        birchbox.wait_until_succeeds(at_home(f"cd shop && git show {ref}:half.txt | grep -q half"), timeout=180)
        # the branch is a push of its own, after that one (sbworkspace.save)
        birchbox.wait_until_succeeds(at_home("cd shop && git show cart:app.txt | grep -q two"), timeout=60)

    with subtest("power cut on the other machine: one agent at work, another start half way, a save half way"):
        ada(oakbox, "touch slow")
        go("slow")
        oakbox.wait_until_succeeds("test -e /home/ada/.sharedbox/workspaces/live/slow.json", timeout=60)
        assert live()["slow"]["state"] == "starting"
        ada(oakbox, "cd trees/cart && systemctl --user stop treehouse-workspaces.timer && echo after > late.txt && "
                    "touch $(git rev-parse --absolute-git-dir)/treehouse-index.lock && rm ~/slow && sync")
        oakbox.crash()
        birchbox.succeed(at_home(f"cd shop && git show {ref}:half.txt | grep -q half"))     # home has the rest meanwhile
        birchbox.fail(at_home(f"cd shop && git show {ref}:late.txt"))
        oakbox.start()
        up(oakbox)
        oakbox.fail("ss -ltn | grep -q ':700'")

    with subtest("after it: saving goes on, and services come back when the agent asks"):
        ada(oakbox, "echo '{}' | box _t3-tick >/dev/null 2>&1; systemctl --user is-active treehouse-workspaces.timer")
        birchbox.wait_until_succeeds(at_home(f"cd shop && git show {ref}:late.txt | grep -q after"), timeout=180)
        ada(oakbox, "cd trees/cart && box workspace env | grep -q :7001 && cd ../slow && box workspace env | grep -q :7002")
        oakbox.succeed("ss -ltn | grep -q ':7001 ' && ss -ltn | grep -q ':7002 '")
        print(live())

    with subtest("home loses power: the other machine says so, and home gets the work when it's back"):
        birchbox.succeed("sync")
        birchbox.crash()
        ada(oakbox, "cd trees/cart && echo alone > alone.txt")
        oakbox.wait_until_succeeds("grep -q 'no other machine took' /home/ada/.sharedbox/workspaces/live/cart.json", timeout=240)
        birchbox.start()
        up(birchbox)
        birchbox.wait_until_succeeds(at_home(f"cd shop && git show {ref}:alone.txt | grep -q alone"), timeout=240)
        assert not live()["cart"].get("save_error"), live()
        rows = birchbox.succeed(at_home("cd shop && git for-each-ref refs/treehouse/away")).splitlines()
        assert len(rows) == 2, rows       # one each: nothing was saved under a second name

    with subtest("home can open it, and services go with their checkouts"):
        birchbox.succeed(at_home("cd shop && cd $(box workspace restore cart) && test $(git status --porcelain | wc -l) = 3 && grep -q two app.txt"))
        ada(oakbox, "git -C shop worktree remove --force ~/trees/cart && git -C shop worktree remove --force ~/trees/slow")
        oakbox.wait_until_fails("ss -ltn | grep -q ':700'", timeout=180)
  '';
}
