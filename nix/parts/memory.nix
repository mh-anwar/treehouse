{ config, lib, ... }:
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
    services.earlyoom = {
      enable = true;
      freeMemThreshold = 8;
      freeMemKillThreshold = 4;
      freeSwapThreshold = 100;
      freeSwapKillThreshold = 100;
      reportInterval = 600;
      enableNotifications = false;
      extraArgs = [
        "--prefer" "^(python|python3|python3[.][0-9]+|pytest|cargo|rustc|cc1|cc1plus|gcc|g[+][+]|clang|clang[+][+]|ld|lld|mold|dolt|java|node-worker|tsc|esbuild|vitest|jest|vite|chrome|chromium|qemu-system-x86|go)$"
        "--avoid" "^(sshd|sshd-session|systemd|systemd-.*|tailscaled|t3|t3-resource-mon|claude|claude[.]exe|codex|codex-exec|opencode|antigravity|agy|dockerd|containerd|containerd-shim.*|rootlesskit|slirp4netns|pasta.*|earlyoom|bash|tmux.*|gc|deid|sharedbox-gate|sharedbox-web|sharedbox-admin|sharedbox-netgu|cloudflared|cli-proxy-api|nix-daemon)$"
      ];
    };

    systemd.oomd = {
      enable = true;
      settings.OOM.DefaultMemoryPressureDurationSec = "30s";
    };
    systemd.services."user@".serviceConfig = {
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
