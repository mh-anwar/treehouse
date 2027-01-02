{ config, lib, pkgs, options, ... }:
# treehouse itself: the package at its usual paths, its units, accounts, state, PATH, and the state setup
# (install.sh --state-only) after every switch. docs/nixos.md section 4.
let
  cfg = config.services.treehouse;
  pkg = cfg.package;
  # fixed ids, the same on every treehouse machine (synced and restored files keep their owners)
  ids = cfg.serviceIds;

  # The same kernel settings install.sh puts in /etc/sysctl.d on other distros, read from the repo's own
  # etc/sysctl-*.conf (one source of truth; `box tune` checks the live values).
  sysctlFiles = lib.filter (n: lib.hasPrefix "sysctl-" n && lib.hasSuffix ".conf" n)
    (builtins.attrNames (builtins.readDir ../../etc));
  parseSysctl = text: lib.listToAttrs (lib.concatMap (line:
    let l = lib.trim (builtins.head (lib.splitString "#" line));
        kv = lib.splitString "=" l;
    in if l == "" || builtins.length kv != 2 then [ ]
       else let v = lib.trim (builtins.elemAt kv 1); in
         [ (lib.nameValuePair (lib.trim (builtins.elemAt kv 0))
             (if builtins.match "[0-9]+" v != null then lib.toInt v else v)) ])
    (lib.splitString "\n" text));
  repoSysctl = lib.foldl' (acc: f: acc // parseSysctl (builtins.readFile (../../etc + "/${f}"))) { } sysctlFiles;

  # Declared settings: a file treehouse reads after sharedbox.conf (lib/sbcommon.py), never written at runtime.
  settingsText = lib.concatStrings (lib.mapAttrsToList (k: v:
    "${k}=${if builtins.isBool v then (if v then "1" else "0") else toString v}\n") cfg.settings);

  # Units that always run. The rest are switched at runtime by treehouse (drop-ins in
  # /etc/systemd/system.attached, lib/sbunits.py), because a dashboard setting decides them.
  alwaysServices = [ "sharedbox-web" "sharedbox-checkq" "sharedbox-tune" "sharedbox-agent-guard" ];
  alwaysTimers = [ "sharedbox-janitor" "sharedbox-tools-update" "sharedbox-tick" "sharedbox-fed"
                   "sharedbox-health-sample" "sharedbox-health-check" "sharedbox-wifi-guard"
                   "sharedbox-drives"  # idle folders in /tmp go to a second drive (SPARE_DRIVES)
                   "sharedbox-sweep"   # the smart janitor (reports only unless JANITOR_MODE=act)
                   # the other machines: an alert and a wake-up only for one that dropped off unplanned and didn't
                   # come back by itself (planned work: `box maintenance on`)
                   "sharedbox-recovery-watch" ];
  alwaysPaths = [ "sharedbox-provision" "sharedbox-requests" "sharedbox-join" ];
  # Long-running services restart onto new code when the package changes (their unit files point at the
  # stable /usr/lib/sharedbox path, so the files themselves don't change).
  daemons = [ "sharedbox-web" "sharedbox-checkq" "sharedbox-agent-guard" "sharedbox-gate"
              "sharedbox-telegram" "sharedbox-cloudflared" "sharedbox-backup-serve" "sharedbox-successor" ];

  # What this machine's configuration says, for the checks of update steps (lib/sbnews.py): treehouse.nix is written once,
  # at setup, so only the evaluated options tell which newer ones it never heard of. "set": chosen by a configuration, not a
  # default; "value" only for plain ones (a package or a submodule would pull its build in).
  plain = v: builtins.isBool v || builtins.isInt v || builtins.isString v || v == null;
  optionFacts = path: opts: lib.concatLists (lib.mapAttrsToList (name: o:
    let here = path ++ [ name ]; in
    if !(lib.isOption o) then optionFacts here o
    else let v = builtins.tryEval o.value; in [ (lib.nameValuePair (lib.concatStringsSep "." here) ({
      set = o.highestPrio < (lib.mkDefault null).priority;
    } // lib.optionalAttrs (o.isDefined && v.success && plain v.value) {
      value = if builtins.isString v.value then builtins.unsafeDiscardStringContext v.value else v.value;
    })) ]) opts);

  bash = "/run/current-system/sw/bin/bash";
  # envfs answers /usr/bin/NAME and /bin/NAME from the caller's PATH, then from this folder: a fixed path (the
  # /usr/bin mount never changes between versions) that points at this version's links, setuid wrappers first.
  fallbackDir = "/run/treehouse-bin";
  # its content, one link per program, made when the system is built: making ~1,800 links at every start and switch
  # took 2 s or more
  fallbackBin = pkgs.runCommandLocal "treehouse-bin" { } ''
    mkdir -p "$out"
    for n in ${lib.concatStringsSep " " (lib.attrNames config.security.wrappers)}; do
      ln -s "/run/wrappers/bin/$n" "$out/$n"
    done
    for f in ${config.system.path}/bin/* ${config.system.path}/sbin/*; do
      n=''${f##*/}
      [ -L "$out/$n" ] || ln -s "/run/current-system/sw/bin/$n" "$out/$n"
    done
    ln -sfn ${config.environment.usrbinenv} "$out/env"
    ln -sfn ${config.environment.binsh} "$out/sh"
  '';
  # The PATH treehouse's code, its units and every account's T3 expect: its shims first, then the setuid
  # wrappers and the system profile.
  sysPath = "/usr/local/bin:/usr/local/sbin:/run/wrappers/bin:/run/current-system/sw/bin:/usr/bin:/bin";
in
lib.mkIf cfg.enable (lib.mkMerge [ {
  services.treehouse.settings.NOTIFY = lib.mkDefault (if cfg.quiet then "quiet" else "all");
  # recovery SSH (a second sshd) is the Debian/Ubuntu way in when the system's sshd is broken; on NixOS a broken
  # sshd never gets blessed, and early-boot SSH and the rescue system cover the rest
  services.treehouse.settings.RECOVERY_SSH = lib.mkDefault "off";
  environment.etc."treehouse/settings.conf".text =
    "# Set by the NixOS configuration (services.treehouse.settings). These keys win over sharedbox.conf.\n"
    + settingsText;
  environment.etc."treehouse/version".text = "${pkg.version}\n";
  environment.etc."treehouse/options.json".text = builtins.toJSON (lib.listToAttrs (optionFacts [ ] options.services.treehouse));
  # Codex sends new sessions to the machine with room too (the file says why it is machine-wide). An owner with their own
  # requirements sets this to their file.
  environment.etc."codex/requirements.toml".source = lib.mkDefault ../../etc/codex-requirements.toml;

  systemd.packages = [ pkg ];
  systemd.services = lib.mkMerge [
    (lib.genAttrs alwaysServices (_: { wantedBy = [ "multi-user.target" ]; }))
    (lib.genAttrs daemons (_: { restartTriggers = [ pkg ]; }))
    # Keep the old listeners available during activation. NixOS still restarts changed units
    # after the new paths are ready. Never defer a stop when a service is removed.
    (lib.genAttrs [ "sharedbox-web" "sharedbox-gate" "sharedbox-cloudflared" ]
      (_: { stopIfChanged = false; }))
    {
      # install.sh --state-only: config file and migrations, state folders, federation key, slice limits,
      # agent launchers, runtime-switched units, backups, tune, agent rules. After every boot and every
      # switch that changes treehouse.
      # Not ordered before multi-user.target (no default dependencies): boot completion and the health gate
      # never wait for it, and its own `systemctl restart` of treehouse's services can't wait for it either.
      treehouse-setup = {
        description = "treehouse: set up state for this version (install.sh --state-only)";
        wantedBy = [ "multi-user.target" ];
        after = [ "basic.target" "network-online.target" "systemd-tmpfiles-setup.service" "tailscaled.service" ];
        wants = [ "network-online.target" ];
        before = [ "shutdown.target" ];
        conflicts = [ "shutdown.target" ];
        unitConfig.DefaultDependencies = false;
        restartTriggers = [ pkg config.environment.etc."treehouse/settings.conf".source ];
        path = [ "/usr/local" "/run/wrappers" "/run/current-system/sw" ];
        environment = { SHAREDBOX_NO_REPORT = "1"; PYTHONDONTWRITEBYTECODE = "1"; };
        serviceConfig = {
          Type = "oneshot";
          RemainAfterExit = true;
          # --admins: only when it makes sharedbox.conf (a new machine); an existing one keeps its own list
          ExecStart = "${pkg}/share/treehouse/src/install.sh --apply --state-only --no-tools --admins ${cfg.owner}";
          TimeoutStartSec = "15min";
        };
      };
      # The coding agents and their toolchains, once, in the background (sharedbox-tools; nightly updates
      # come from sharedbox-tools-update.timer). A step that failed (a website down, no network yet) leaves tools-retry:
      # it tries again after 2 minutes, then less often up to every half hour, 12 times, and again at the next start.
      treehouse-tools-first = {
        description = "treehouse: first download of the coding agents and toolchains";
        wantedBy = [ "multi-user.target" ];
        after = [ "basic.target" "treehouse-setup.service" "network-online.target" ];
        wants = [ "network-online.target" ];
        before = [ "shutdown.target" ];
        conflicts = [ "shutdown.target" ];
        unitConfig = {
          ConditionPathExists = [ "|!/var/lib/sharedbox/tools.json" "|/var/lib/sharedbox/tools-retry" ];
          DefaultDependencies = false;
          StartLimitIntervalSec = "1d";
          StartLimitBurst = 12;
        };
        path = [ "/usr/local" "/run/wrappers" "/run/current-system/sw" ];
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "/usr/lib/sharedbox/sharedbox-tools install";
          TimeoutStartSec = "2h";
          Restart = "on-failure";
          RestartSec = "2min";
          RestartSteps = 4;
          RestartMaxDelaySec = "30min";
          Nice = 10;
        };
      };
    }
  ];
  systemd.timers = lib.genAttrs alwaysTimers (_: { wantedBy = [ "timers.target" ]; });
  systemd.paths = lib.genAttrs alwaysPaths (_: { wantedBy = [ "multi-user.target" ]; });

  # /usr/lib/sharedbox and /usr/share/sharedbox point at this version's package, swapped atomically on every
  # activation (so a rollback, or booting an older version, also brings that version's code back).
  system.activationScripts.treehousePaths = {
    deps = [ "specialfs" ];
    text = ''
      mkdir -p /usr/lib /usr/share /usr/local/bin /usr/local/sbin /opt/sharedbox
      for pair in "${pkg}/lib/sharedbox:/usr/lib/sharedbox" "${pkg}/share/sharedbox:/usr/share/sharedbox"; do
        src=''${pair%%:*} dst=''${pair#*:}
        if [ -d "$dst" ] && [ ! -L "$dst" ]; then mv "$dst" "$dst.pre-nixos.$(date +%s)"; fi
        ln -sfn "$src" "$dst.new" && mv -T "$dst.new" "$dst"
      done
      # the commands people and agents type
      ln -sfn /usr/lib/sharedbox/box /usr/local/bin/box
      for c in sharedbox-admin sharedbox-janitor sharedbox-tools sharedbox-health sharedbox-recovery sharedbox-tune sharedbox-netguard sharedbox-backup sharedbox-successor sharedbox-witness; do
        ln -sfn "/usr/lib/sharedbox/$c" "/usr/local/sbin/$c"
      done
    '';
  };

} {
  # ---------- accounts ----------
  users.mutableUsers = true;        # invites and federation create friends' accounts with useradd
  users.manageLingering = false;    # their T3 and servers run without a login; NixOS must not reset linger
  users.groups = {
    # fixed ids only where they must match files already on disk (a converted machine keeps the old ones);
    # otherwise NixOS picks free ones and keeps them (/var/lib/nixos/uid-map)
    friends.gid = ids.friends;
    ssh-users.gid = ids.sshUsers;
    sharedbox.gid = ids.sharedboxGroup;
    sbshared.gid = ids.sbsharedGroup;
    ${cfg.owner}.gid = lib.mkDefault cfg.ownerUid;
  };
  users.users = {
    sharedbox = { isSystemUser = true; uid = ids.sharedbox; group = "sharedbox"; home = "/nonexistent"; };
    sbshared = { isSystemUser = true; uid = ids.sbshared; group = "sbshared"; home = "/srv/shared"; };
    ${cfg.owner} = {
      isNormalUser = true;
      uid = cfg.ownerUid;
      group = lib.mkOverride 900 cfg.owner;  # a personal group, as on other distros (isNormalUser defaults to "users")
      # sbshared: treehouse adds every admin to it at runtime, but a declared user's groups are reset to the
      # declared list on every switch, so it is declared here
      extraGroups = [ "wheel" "systemd-journal" "adm" "kvm" "sbshared" ]
        ++ lib.optional config.virtualisation.docker.enable "docker";
      openssh.authorizedKeys.keys = cfg.ownerKeys;
      shell = pkgs.bashInteractive;
      # a converted machine keeps the owner account's old range: files of rootless containers are owned by those ids
      subUidRanges = [ { startUid = cfg.ownerSubIdStart; count = 65536; } ];
      subGidRanges = [ { startGid = cfg.ownerSubIdStart; count = 65536; } ];
    };
    root.openssh.authorizedKeys.keys = cfg.ownerKeys;
  };
  # Friends get this when their account is made (sbadminaccounts.py). The owner account comes from this file, and
  # without it their servers (`box serve`) stop when their last SSH session ends and don't start at boot.
  systemd.services.treehouse-owner-linger = {
    description = "treehouse: the owner account's servers run without a login";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-logind.service" ];
    unitConfig.ConditionPathExists = "!/var/lib/systemd/linger/${cfg.owner}";
    serviceConfig = { Type = "oneshot"; ExecStart = "${config.systemd.package}/bin/loginctl enable-linger ${cfg.owner}"; };
  };
  environment.shells = [ pkgs.bashInteractive ];
  security.sudo.extraRules = lib.mkIf cfg.ownerPasswordlessSudo [
    { users = [ cfg.owner ]; commands = [ { command = "ALL"; options = [ "NOPASSWD" ]; } ]; }
  ];

  # NixOS rewrites /etc/subuid and /etc/subgid from declared users on every activation, which would drop the
  # ranges of accounts treehouse made with useradd. A copy is kept and merged back.
  system.activationScripts.treehouseRuntimeSubids = {
    deps = [ "users" ];
    text = ''
      for kind in subuid subgid; do
        keep=/var/lib/treehouse/$kind.runtime
        [ -f "$keep" ] || continue
        while IFS=: read -r name start count; do
          [ -n "$name" ] || continue
          ${pkgs.getent}/bin/getent passwd "$name" >/dev/null || continue
          grep -q "^$name:" /etc/$kind || echo "$name:$start:$count" >> /etc/$kind
        done < "$keep"
      done
    '';
  };
  systemd.paths.treehouse-save-subids = {
    wantedBy = [ "multi-user.target" ];
    pathConfig.PathChanged = [ "/etc/subuid" "/etc/subgid" ];
  };
  systemd.services.treehouse-save-subids = {
    description = "treehouse: remember subordinate ids of accounts made at runtime";
    serviceConfig.Type = "oneshot";
    path = [ pkgs.getent pkgs.coreutils pkgs.diffutils pkgs.gnugrep ];
    script = ''
      mkdir -p /var/lib/treehouse
      for kind in subuid subgid; do
        [ -f /etc/$kind ] || continue
        keep=/var/lib/treehouse/$kind.runtime
        tmp=$(mktemp "$keep.XXXXXX")
        [ -f "$keep" ] && cat "$keep" > "$tmp"
        while IFS=: read -r name start count; do
          uid=$(getent passwd "$name" | cut -d: -f3)
          # every account made at runtime or carried over (friends from 2000, other people's accounts from 1000),
          # not the owner (declared above)
          [ -n "$uid" ] && [ "$uid" -ge 1000 ] && [ "$uid" -le 59999 ] && [ "$name" != ${lib.escapeShellArg cfg.owner} ] || continue
          grep -q "^$name:" "$tmp" || echo "$name:$start:$count" >> "$tmp"
        done < /etc/$kind
        # on the disk before it replaces the old copy: this runs right after every switch, and a crash or power cut
        # in the next seconds would otherwise leave an empty file, and those accounts without their ranges for good
        if cmp -s "$tmp" "$keep"; then
          rm -f "$tmp"
        else
          chmod 0644 "$tmp"
          sync "$tmp"
          mv -f "$tmp" "$keep"
        fi
      done
    '';
  };

} {
  # ---------- paths treehouse's code and the agents expect ----------
  # treehouse's code and every agent run commands as /usr/bin/NAME, /bin/bash and with PATH=/usr/local/bin:/usr/bin:/bin
  # #!/bin/bash, #!/usr/bin/python3 and treehouse's fixed PATH resolve
  services.envfs.enable = true;
  fileSystems."/usr/bin".options = lib.mkForce [ "bind-mount=/bin" "fallback-path=${fallbackDir}" "nofail" ];
  system.activationScripts.treehouseBin = {
    deps = [ "specialfs" ];
    text = ''
      ln -sfn ${fallbackBin} ${fallbackDir}.new
      # versions before this link had a folder there. It is moved aside, not emptied: programs that run now may have it
      # mounted (a check from another machine, lib/sbroute.py). /run is empty again after the next start.
      if [ -d ${fallbackDir} ] && [ ! -L ${fallbackDir} ]; then mv -T ${fallbackDir} ${fallbackDir}.before-$$; fi
      mv -T ${fallbackDir}.new ${fallbackDir}
    '';
  };

  # downloaded binaries (T3, the agents' native builds, node) need a normal program loader; the devbox part adds
  # the libraries prebuilt tools expect
  programs.nix-ld.enable = true;

  systemd.tmpfiles.rules = [
    "d /var/lib/treehouse 0755 root root -"
    "d /etc/profile.d 0755 root root -"
    "d /srv/teams 0755 root root -"
    # hardcoded /sbin and /usr/sbin paths (shutdown, modprobe, wpa_supplicant) resolve through envfs's /usr/bin
    "L+ /sbin - - - - /usr/bin"
    "L+ /usr/sbin - - - - /usr/bin"
    # each account's T3 socket proxy unit uses this path
    "d /usr/lib/systemd 0755 root root -"
    "L+ /usr/lib/systemd/systemd-socket-proxyd - - - - ${config.systemd.package}/lib/systemd/systemd-socket-proxyd"
  ];
  environment.localBinInPath = true;   # ~/.local/bin: where `uv tool install` and pipx put an account's own programs
  environment.extraInit = ''
    case ":$PATH:" in *":/usr/local/bin:"*) ;; *) export PATH="/usr/local/bin:/usr/local/sbin:$PATH" ;; esac
    # last, so they replace nothing: where `go install` and `cargo install` put an account's own programs
    case ":$PATH:" in *":$HOME/go/bin:"*) ;; *) export PATH="$PATH:$HOME/go/bin:$HOME/.cargo/bin" ;; esac
  '';
  # treehouse's login summary and the agent environment sharedbox-tune writes (/etc/profile.d/60-sharedbox-*.sh)
  environment.loginShellInit = ''
    . ${pkg}/share/treehouse/src/share/profile.sh
    for f in /etc/profile.d/60-sharedbox-*.sh; do [ -r "$f" ] && . "$f"; done
    unset f
  '';
  environment.etc."environment.d/60-sharedbox-t3.conf".text = "T3CODE_TELEMETRY_ENABLED=false\n";
  systemd.settings.Manager = {
    DefaultEnvironment = "PATH=${sysPath}";
    DefaultLimitNOFILE = "65536:524288";
  };
  # User managers take PATH from /etc/environment.d/50-systemd-path.conf (NixOS writes it), which overrides
  # DefaultEnvironment: every account's T3 must find /usr/local/bin first.
  environment.etc."environment.d/50-systemd-path.conf".text = lib.mkForce ''
    PATH="/usr/local/bin:/run/wrappers/bin:$HOME/.nix-profile/bin:$HOME/.local/state/nix/profile/bin:/etc/profiles/per-user/$USER/bin:/nix/var/nix/profiles/default/bin:/run/current-system/sw/bin"
  '';
  systemd.user.settings.Manager = {
    DefaultLimitNOFILE = "65536:524288";
    DefaultEnvironment = "PATH=/usr/local/bin:/run/wrappers/bin:/run/current-system/sw/bin:/usr/bin:/bin"
      + lib.optionalString cfg.devbox.enable " LD_LIBRARY_PATH=/run/current-system/sw/share/nix-ld/lib";
  };
  environment.systemPackages = [ pkg ] ++ (with pkgs; [
    python3 git openssh getent shadow acl util-linux iproute2 procps psmisc lsof curl rsync jq
    restic openssl smartmontools ethtool iw cloudflared sqlite
  ]) ++ map (n: lib.attrByPath (lib.splitString "." n) (throw "services.treehouse.extraPackages: no package ${n}") pkgs)
    cfg.extraPackages;

  # treehouse's kernel settings (etc/sysctl-*.conf) and modules
  boot.kernel.sysctl = lib.mapAttrs (_: v: lib.mkDefault v) repoSysctl;
  boot.kernelModules = [ "tcp_bbr" ];
  # every account may use KVM (VM tests, Android emulators), as on other distros
  services.udev.extraRules = ''
    KERNEL=="kvm|vhost-net|vhost-vsock", MODE="0666"
  '';
  # `sharedbox-tune apply` writes the machines of BOXES there: one reused connection to each
  programs.ssh.extraConfig = "Include /etc/ssh/ssh_config.d/*.conf";
  # git: shared servers' code belongs to sbshared, so friends' checkouts there aren't "dubious"; and the speed
  # settings sharedbox-tune writes to /etc/gitconfig elsewhere (lib/sharedbox-tune GIT_SYSTEM_SETTINGS)
  programs.git = {
    enable = true;
    config = {
      safe.directory = [ "/srv/shared/*" ];
      core = { commitGraph = true; untrackedCache = true; preloadIndex = true; };
      fetch.writeCommitGraph = true;
      gc.writeCommitGraph = true;
      protocol.version = 2;
      # A new worktree gets its project's packages (lib/sharedbox-fresh-copy). git calls this with the commit before, all
      # zeros for a new copy, so an ordinary checkout costs one shell. It always succeeds: git passes its exit code on.
      hook.treehouse-fresh-copy = {
        event = "post-checkout";
        command = "f() { case $1 in *[!0]*) ;; *) [ -x /usr/lib/sharedbox/sharedbox-fresh-copy ] && /usr/lib/sharedbox/sharedbox-fresh-copy hook ;; esac; :; }; f";
      };
    };
  };
  # cron/at sessions would skip the account slices: there is no cron on a treehouse NixOS machine
  services.cron.enable = lib.mkDefault false;
} ])
