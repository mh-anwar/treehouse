{ self, pkgs, lib }:
# A test's browser on the other machine (lib/sbbrowser.py), with what is installed: an ordinary `npx playwright test` on
# birchbox, whose app is only on birchbox, gets its Chromium on oakbox by treehouse's own choice.
#   vm-browsers           where browsers go, the limit both accounts share, what another account on oakbox can see, a test
#                         runner that is busy, a page that wants too much memory, and what is left when the run or the machine ends
#   vm-browser-features   browser-features.spec.js with the browser here and there: every value compared
let
  playwright = pkgs.playwright-test;
  browsers = pkgs.playwright-driver.browsers-chromium;
  machine = name: cores: { pkgs, ... }: let ip = if name == "birchbox" then "100.64.0.1" else "100.64.0.2"; in {
    imports = [ self.nixosModules.default ];
    virtualisation = { inherit cores; memorySize = if name == "birchbox" then 7168 else 14336; diskSize = 8192; };
    networking.hostName = name;
    networking.interfaces.eth1.ipv4.addresses = lib.mkForce [
      { address = ip; prefixLength = 24; }
    ];
    networking.firewall.trustedInterfaces = [ "eth1" ];
    time.timeZone = if name == "birchbox" then "America/St_Johns" else "Asia/Tokyo";
    networking.hosts = lib.mkIf (name == "birchbox") { "127.0.0.1" = [ "only-here.example" ]; };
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
        WEB_BIND = ip; MAIL_TO = "ada@example.net"; AUTO_UPDATE = "0";
        ROUTE_CHECKS = "pure test browser"; BROWSER_SLOTS = "2";
        CHECK_SLOTS = "0";      # its queue would let two test runs start at a time, and nothing would meet the limit
      };
    };
    environment.systemPackages = [ pkgs.nodejs pkgs.bubblewrap pkgs.passt pkgs.rsync pkgs.openssl pkgs.fontconfig ];
    fonts.packages = [ pkgs.dejavu_fonts ];
    system.extraDependencies = [ playwright browsers ];
    users.users = lib.genAttrs [ "bob" "carol" ] (n: {
      isNormalUser = true; uid = if n == "bob" then 2000 else 2001;
    });
    boot.kernel.sysctl."vm.panic_on_oom" = lib.mkForce 0;      # the test driver's 2 turns a full group into a dead machine
    services.smartd.enable = lib.mkForce false;
  };
  config = pkgs.writeText "playwright.config.js" ''
    const port = process.env.PORT || 3000;
    module.exports = {
      testDir: "tests", timeout: 200000, workers: 1, reporter: "list",
      use: { channel: "chromium", baseURL: `http://localhost:''${port}` },
      webServer: { command: "node server.js", url: `http://localhost:''${port}`, reuseExistingServer: true },
    };
  '';
  server = pkgs.writeText "server.js" ''
    require("http").createServer((q, r) => { r.setHeader("content-type", "text/html"); r.end("<h1>the app on birchbox</h1><input type=file>"); })
      .listen(process.env.PORT || 3000, "127.0.0.1");
  '';
  spec = pkgs.writeText "a.spec.js" ''
    const { test, expect } = require("@playwright/test");
    test("the app", async ({ page }) => {
      for (const end = Date.now() + 1000 * (process.env.SECS || 1); ;) {
        await page.goto("/");
        await expect(page.getByRole("heading")).toHaveText("the app on birchbox");
        if (Date.now() > end) break;
        await page.waitForTimeout(300);
      }
      await page.setInputFiles("input", __filename);
      expect(await page.evaluate(() => document.querySelector("input").files[0].text())).toContain("the app on birchbox");
      console.log("cores " + await page.evaluate(() => navigator.hardwareConcurrency));
    });
    if (process.env.MORE) test("a busy runner", async ({ page }) => {
      await page.goto("/");
      await page.evaluate(() => { setInterval(() => console.log("x".repeat(20000)), 5); });
      await page.waitForTimeout(500);
      require("child_process").execSync("sleep 20");
      expect(await page.evaluate(() => 1 + 1)).toBe(2);
    });
    if (process.env.MORE) test("a greedy page", async ({ page }) => {
      await page.goto("/");
      await page.evaluate(() => { const a = []; for (let i = 0; i < 40; i++) a.push(new Uint8Array(1e8).fill(i + 1)); return a.length; });
    });
  '';
  start = ''
    import json
    start_all()
    both = [birchbox, oakbox]
    for m in both:
        m.wait_for_unit("treehouse-setup.service", timeout=600)
        m.wait_for_unit("sharedbox-web.service")
        m.wait_for_open_port(22)
        m.succeed("loginctl enable-linger bob carol")
        m.wait_for_unit("user@2000.service")
        m.wait_for_unit("user@2001.service")

    def line(user, port=3000, secs=1, env=""):
        return (f"su - {user} -c 'cd app && PATH=/usr/lib/sharedbox/route-bin:$PATH TREEHOUSE_ROUTE=why PORT={port} SECS={secs} {env} "
                f"npx --no-install playwright test > log-{port} 2>&1; echo ended with $? >> log-{port}'")

    def run(user="bob", **kw):
        birchbox.succeed(line(user, **kw), timeout=300)
        out = birchbox.succeed(f"cat /home/{user}/app/log-3000")
        print(out)
        return out

    def state(user="bob"):
        return json.loads(birchbox.succeed(f"cat /home/{user}/.sharedbox/route/browsers.json"))

    for user in ("bob", "carol"):
        birchbox.succeed(f"su - {user} -c 'mkdir -p ~/.ssh ~/.cache/ms-playwright app/tests app/node_modules/.bin && "
            "ssh-keygen -q -t ed25519 -N \"\" -f ~/.ssh/id_ed25519 && cp -rL --no-preserve=mode,ownership ${browsers}/chromium-* ~/.cache/ms-playwright/ && "
            "chmod -R u+x ~/.cache/ms-playwright && ln -s ${playwright}/lib/node_modules/* app/node_modules/ && "
            "ln -s ${playwright}/lib/node_modules/@playwright/test/cli.js app/node_modules/.bin/playwright && "
            "cp ${config} app/playwright.config.js && cp ${server} app/server.js && cp ${spec} app/tests/a.spec.js && echo {} > app/package.json && git -C app init -q'")
        key = birchbox.succeed(f"cat /home/{user}/.ssh/id_ed25519.pub").strip()
        oakbox.succeed(f"su - {user} -c 'mkdir -p -m 700 ~/.ssh && echo \"{key}\" > ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys'")

    def calm():
        # the room treehouse itself counts there: the start of a VM, or the run before, fills it for a while
        birchbox.wait_until_succeeds("su - bob -c 'box boxes' | awk '/^ *oakbox/ && $NF >= 4.5 { f = 1 } END { exit !f }'", timeout=600)
        birchbox.succeed("rm -f /run/user/*/treehouse-route/browser-rooms.json")
    calm()

    with subtest("the first run stays here and gets the other machine ready in the background"):
        for user in ("bob", "carol"):
            out = run(user)
            assert "cores 2" in out and "ended with 0" in out, out
            birchbox.wait_until_succeeds(f"grep -q '\"ok\": true' /home/{user}/.sharedbox/route/browsers.json", timeout=120)
            print(state(user))

    calm()
  '';
  run = name: script: pkgs.testers.runNixOSTest {
    name = "treehouse-${name}";
    nodes = { birchbox = machine "birchbox" 2; oakbox = machine "oakbox" 8; };
    testScript = start + script;
  };
in
{
  vm-browsers = run "browsers" ''
    listening = oakbox.succeed("ss -Hltnu | awk '{print $1, $5}' | sort")

    with subtest("the next one's browser runs on the machine with room, chosen by itself, and sees the app here"):
        out = run()
        assert "cores 8" in out and "ended with 0" in out, out
        assert "oakbox: ready for" in birchbox.succeed("su - bob -c 'box route browsers'")

    with subtest("a switch for browsers only"):
        birchbox.succeed("su - bob -c 'box route browsers off'")
        assert "cores 2" in run()
        birchbox.succeed("su - bob -c 'box route browsers on'")

    calm()
    birchbox.succeed(line("bob", secs=60, env="http_proxy=http://bob:hunter2@localhost:9 no_proxy=localhost") + " >&2 & echo")
    oakbox.wait_until_succeeds("pgrep -u bob -f type=renderer", timeout=60)

    with subtest("everything the browser starts is in one group with a limit, below the machine's own work"):
        groups = oakbox.succeed("for p in $(pgrep -u bob chrome); do cat /proc/$p/cgroup; done | sort -u").split()
        print(groups)
        assert len(groups) == 1 and "/browsers.slice/browser-2000-" in groups[0], groups
        g = "/sys/fs/cgroup" + groups[0].split("::")[1]
        assert oakbox.succeed(f"cat {g}/memory.max /sys/fs/cgroup/browsers.slice/cpu.weight").split() == [str(2 << 30), "20"]
        n, inside = int(oakbox.succeed("pgrep -c -u bob chrome")), int(oakbox.succeed(f"wc -l < {g}/cgroup.procs"))
        assert n > 2 and inside > n, (n, inside)
        # Chromium gives its pages 300; soon they are the first to go again
        oakbox.wait_until_succeeds("[ $(cat /proc/$(pgrep -u bob -f type=renderer | head -1)/oom_score_adj) = 900 ]", timeout=20)
        oakbox.succeed("[ $(cat /proc/$(pgrep -u bob -f type=renderer | head -1)/limits | awk '/core file/{print $5}') = 0 ]")

    with subtest("another account there can't read what it shows or stores, or drive it"):
        def read(user, path):
            """What the account can read of a file or list of a folder."""
            return oakbox.execute(f"su - {user} -c 'if [ -d {path} ]; then ls -A {path}/; else head -c 64 {path} | wc -c; fi' 2>/dev/null")[1].strip()
        assert read("carol", "/proc/self/environ") == "64" and read("bob", "/proc/self/environ") == "64"
        for p in oakbox.succeed("pgrep -u bob chrome").split():
            for f in ("environ", "maps", "smaps", "fd", "root/", "cwd/", "map_files"):
                assert read("carol", f"/proc/{p}/{f}") in ("", "0"), (p, f)
        main = oakbox.succeed("pgrep -o -u bob chrome").strip()
        assert "home" in read("bob", f"/proc/{main}/root/") and read("bob", f"/proc/{main}/environ") == "64"
        assert "treehouse" in oakbox.succeed(f"su - bob -c 'ls -A /proc/{main}/root/tmp'")
        oakbox.fail("ls /tmp | grep -iE 'playwright|treehouse'")
        oakbox.succeed("su - bob -c 'ls ~/.cache/treehouse/browsers/*/browser' | grep -q .")
        oakbox.fail("su - carol -c 'ls /home/bob/.cache/treehouse'")
        oakbox.succeed("[ $(stat -c %a /home/bob/.cache/treehouse/browsers) = 700 ]")
        # nothing of it outside bob's home, and nothing listens anywhere
        left = oakbox.succeed("find / -xdev -user bob -not -path '/home/bob/*' -not -path '/proc/*' -perm /o+rx \\( -type f -o -type s -o -type d \\) 2>/dev/null || true")
        assert left.split() in ([], ["/home/bob"]), left
        assert oakbox.succeed("ss -Hltnu | awk '{print $1, $5}' | sort") == listening
        oakbox.fail("ss -Hxa | grep -iE 'chrom|browser' | grep -v /run/treehouse/browsers.sock")      # (root's: asks for a place)
        # a proxy's password reaches the browser, but no command line
        assert "hunter2" in oakbox.succeed(f"tr '\\0' '\\n' < /proc/{main}/environ")
        assert "hunter2" not in oakbox.succeed("ps -eo args")

    with subtest("a run that is stopped here leaves nothing there"):
        birchbox.succeed("pkill -KILL -u bob -f '[c]li.js|[p]laywright'")
        oakbox.wait_until_fails("pgrep -u bob chrome", timeout=30)
        oakbox.wait_until_fails(f"test -e {g}", timeout=30)

    with subtest("several agents of two accounts at once: all pass, never more browsers there than its limit"):
        calm()
        for i in range(6):
            birchbox.succeed(line("bob" if i % 2 else "carol", port=3100 + i, secs=20) + " >&2 & echo")
        most, seen = 0, set()
        for _ in range(60):
            got = oakbox.execute("ls -d /sys/fs/cgroup/browsers.slice/*.scope")[1].split()
            most, seen = max(most, len(got)), seen | set(got)
            if birchbox.execute("[ $(cat /home/*/app/log-31* | grep -c 'ended with') = 6 ]")[0] == 0:
                break
            birchbox.sleep(2)
        logs = birchbox.succeed("tail -n 20 /home/*/app/log-31*")
        print(logs, most, seen)
        assert logs.count("ended with 0") == 6, logs
        there = logs.count("cores 8")
        assert most == 2 and 2 <= there < 6 and logs.count("cores 2") == 6 - there, (most, there, logs)
        assert "oakbox: it has no room for another browser" in logs, logs

    with subtest("a busy test runner is no lost machine, and a page that needs too much memory says so"):
        calm()
        birchbox.succeed("sed -i 's/\"until\": [0-9.]*/\"until\": 0/g' /home/bob/.sharedbox/route/browsers.json")
        birchbox.execute(line("bob", env="MORE=1"), timeout=120)
        out = birchbox.succeed("cat /home/bob/app/log-3000")
        print(out)
        assert "cores 8" in out and "2 passed" in out and "a greedy page" in out and "needed more than the 2 GB" in out, out
        assert "is gone" not in out, out
        assert "cores 2" in run()
        birchbox.succeed("rm /home/bob/.sharedbox/route/browsers.json; cp /home/carol/.sharedbox/route/browsers.json /home/bob/.sharedbox/route/; chown bob /home/bob/.sharedbox/route/browsers.json")

    with subtest("the machine with the browser dies: the test says why, the next one runs here"):
        calm()
        birchbox.succeed("rm /home/bob/app/log-3000; sed -i 's/\"until\": [0-9.]*/\"until\": 0/g' /home/bob/.sharedbox/route/browsers.json")
        birchbox.succeed(line("bob", secs=60) + " >&2 & echo")
        oakbox.wait_until_succeeds("pgrep -u bob -f type=renderer", timeout=60)
        oakbox.crash()
        birchbox.wait_until_succeeds("grep -q 'ended with' /home/bob/app/log-3000", timeout=90)
        out = birchbox.succeed("cat /home/bob/app/log-3000")
        print(out)
        assert "ended with 1" in out and "is gone: the machine" in out, out
        out = run()
        assert "cores 2" in out and "ended with 0" in out, out
  '';
  vm-browser-features = run "browser-features" ''
    birchbox.succeed("ip addr add 11.22.33.44/32 dev lo")      # a public address, as far as a browser knows
    birchbox.succeed("su - bob -c 'cd app && cp ${./browser-features.spec.js} tests/features.spec.js && "
        "openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=localhost -days 9 -keyout c.key -out c.pem 2>&1'")

    def features(where):
        env = f"OUT=$HOME/{where}.json PUBLIC=11.22.33.44 OWN=100.64.0.1 NAMED=only-here.example CERT=$PWD/c TREEHOUSE_ROUTE={where}"
        rc, out = birchbox.execute(f"su - bob -c 'cd app && PATH=/usr/lib/sharedbox/route-bin:$PATH {env} npx --no-install playwright test features 2>&1'", timeout=150)
        print(out)
        assert rc == 0, out
        return json.loads(birchbox.succeed(f"cat /home/bob/{where}.json"))

    here = features("local")
    calm()
    there = features("why")
    listed = {"navigator.hardwareConcurrency", "navigator.deviceMemory", "storage quota"}      # docs/multibox.md, "Differences"
    assert there["navigator.hardwareConcurrency"] == 8 and here["navigator.hardwareConcurrency"] == 2
    for k in here:
        print(f"{'same' if here[k] == there[k] else 'DIFFERENT'} {k}: {json.dumps(here[k])[:150]}" + ("" if here[k] == there[k] else f" | there: {json.dumps(there[k])[:150]}"))
    wrong = {k: (here[k], there[k]) for k in here if here[k] != there[k] and k not in listed}
    assert not wrong, wrong
    assert here["webrtc"][0] == "open" and here["public page asks localhost"].startswith("TypeError"), here      # it would notice
  '';
}
