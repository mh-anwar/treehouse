{ config, lib, pkgs, ... }:
# No machine may freeze from memory pressure (docs/nixos.md 3.5): the same numbers sharedbox-tune applies on
# other distros, as NixOS options.
let
  tcfg = config.services.treehouse;
  cfg = tcfg.memory;
in
{
  options.services.treehouse.memory = {
    enable = lib.mkEnableOption "earlyoom, systemd-oomd, zswap and a swap file" // { default = true; };
    swapSizeGB = lib.mkOption {
      type = lib.types.int;
      default = 8;
      description = "Size of /swap.treehouse (zswap needs real swap behind it). 0: no swap file.";
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    # earlyoom stops the biggest program a few seconds before RAM runs out, never agents, ssh, T3 or system services. It
    # goes by the kernel's score: size, plus what `heavy` (900), Chromium's pages (300) and agent-guard (20 for what an
    # agent starts) add; agent-guard also takes away the 200 systemd gives an account's services. No --prefer list:
    # that adds 300, as much as 30% of the RAM, so a 10 MB Python page went before a 9 GB build. The kernel's own OOM
    # killer acts only after minutes of thrashing, and systemd-oomd goes by memory pressure over 30 s; earlyoom is the
    # fast last line. It goes by RAM only (free swap 100%): swap here is mostly zswap.
    # Bracket classes ([+], [.]) survive systemd's unescaping and match literally in POSIX ERE.
    # Not in --avoid: node, node-MainThread, MainThread. Node 24 renames its main thread, so every Node program (dev
    # servers, `vercel dev`, build daemons) shows up as MainThread; avoiding it made the 1-1.5 GB processes that fill
    # a machine unkillable, and earlyoom spent ~500 kills on small processes (other people's servers included) while
    # the machine thrashed into a watchdog reset. Agents and T3 keep their own names (claude, codex, t3, ...); T3's
    # 16-50 MB `t3.mjs` launcher is named MainThread but scores low.
    services.earlyoom = {
      enable = true;
      freeMemThreshold = 8;
      freeMemKillThreshold = 4;
      freeSwapThreshold = 100;
      freeSwapKillThreshold = 100;
      reportInterval = 600;
      enableNotifications = false;
      extraArgs = [
        "-P" "${pkgs.writeShellScript "treehouse-stop-note" (builtins.readFile ../../bin/sharedbox-stop-note)}"      # notes what it is about to stop, for the job's agent
        "--avoid" "^(sshd|sshd-session|systemd|systemd-.*|tailscaled|t3|t3-resource-mon|claude|claude[.]exe|codex|codex-exec|opencode|antigravity|agy|dockerd|containerd|containerd-shim.*|rootlesskit|slirp4netns|pasta.*|earlyoom|bash|tmux.*|gc|deid|sharedbox-gate|sharedbox-web|sharedbox-admin|sharedbox-netgu|cloudflared|cli-proxy-api|nix-daemon)$"
      ];
    };

    systemd.services.earlyoom.serviceConfig = { RuntimeDirectory = "treehouse-stopped"; RuntimeDirectoryMode = "0755"; RuntimeDirectoryPreserve = true; };

    # `heavy` jobs of one account, all together (each has its own limit too; system Docker's are in the system's heavy.slice)
    systemd.user.slices.heavy = {
      description = "treehouse: heavy jobs of this account, all together";
      # Weight the entire group against app.slice. More parallel builds must not buy more disk priority.
      sliceConfig = {
        MemoryHigh = "60%"; MemoryMax = "75%"; CPUWeight = 40; IOWeight = lib.mkDefault 20;
        ManagedOOMMemoryPressure = "kill"; ManagedOOMMemoryPressureLimit = "60%";
      };
    };

    systemd.oomd = {
      enable = true;
      settings.OOM.DefaultMemoryPressureDurationSec = "30s";
    };
    systemd.services."user@".serviceConfig = {
      # The stock user manager only delegates pids, memory and cpu. The user slice weights
      # need io too. The manager can redistribute only the enclosing account's share.
      Delegate = lib.mkDefault "pids memory cpu io";
      ManagedOOMMemoryPressure = "kill";
      ManagedOOMMemoryPressureLimit = "80%";
    };

    boot.kernelParams = [ "zswap.enabled=1" "zswap.max_pool_percent=30" ];
    swapDevices = lib.optional (cfg.swapSizeGB > 0) { device = "/swap.treehouse"; size = cfg.swapSizeGB * 1024; };

    boot.kernel.sysctl = {
      "vm.swappiness" = 10;
      "vm.min_free_kbytes" = 262144;
      "vm.watermark_scale_factor" = 200;
      "vm.vfs_cache_pressure" = 50;
      "fs.inotify.max_user_watches" = 1048576;
      "fs.inotify.max_user_instances" = 8192;
    };
    security.pam.loginLimits = [ { domain = "*"; type = "-"; item = "nofile"; value = "524288"; } ];

    # sshd, tailscaled and the container runtime stay away from both OOM killers
    systemd.services.sshd.serviceConfig.ManagedOOMPreference = "omit";
    systemd.services.tailscaled.serviceConfig = { OOMScoreAdjust = -900; ManagedOOMPreference = "omit"; };
    systemd.services.docker.serviceConfig = lib.mkIf config.virtualisation.docker.enable { OOMScoreAdjust = -900; ManagedOOMPreference = "omit"; };
  };
}
