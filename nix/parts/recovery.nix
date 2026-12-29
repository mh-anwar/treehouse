{ config, lib, pkgs, ... }:
# Every failure ends in a working machine or a reboot into something that works, never in a machine waiting
# for a keyboard (docs/nixos.md 3.1):
#  - systemd-boot boot counting: a new version gets `tries` boots; the health gate blesses it. A trial boot
#    that fails the gate reboots; when the tries are used up systemd-boot boots the version that started last
#    (treehouse-boot-order), whatever was installed in between.
#  - the hardware watchdog, armed by systemd in the initrd and the system;
#  - every wait has a deadline (devices 60 s, emergency shells, the initrd, the gate), each ending in a reboot;
#  - kernel panics, oopses and lockups reboot; pstore keeps the log;
#  - SSH in the initrd (port 2222, its own host key, the owner account's keys).
let
  tcfg = config.services.treehouse;
  cfg = tcfg.recovery;
  inherit (lib) mkOption mkEnableOption types;
  bootCountVar = "/sys/firmware/efi/efivars/LoaderBootCountPath-4a67b082-0a4c-41cf-b6c7-440b29bb8c4f";
  sdboot = config.boot.loader.systemd-boot.enable;
  # a legacy-BIOS machine moved in place: the old GRUB counts boots (th_try), NixOS's entries are in /boot/nixos
  # (converted.nix, treehouse-grub-entries; docs/nixos.md 7.1)
  grubMode = tcfg.converted.enable && tcfg.converted.boot == "bios";
  grubenv = "/boot/grub/grubenv";
  lastGood = "/nix/var/nix/profiles/system-profiles/last-good";
  # exit 0 when this boot is NOT one of the blessed version (used as an ExecCondition: skipped otherwise)
  unblessed = pkgs.writeShellScript "treehouse-unblessed" ''
    b=$(${pkgs.coreutils}/bin/readlink -f /run/booted-system)
    g=$(${pkgs.coreutils}/bin/readlink -f ${lastGood} 2>/dev/null || true)
    [ -n "$b" ] && [ "$b" != "$g" ]
  '';
  # grubMode: until the machine is promoted every boot is a trial (a version blessed on one trial boot that fails
  # the next must still end in the old system); promoted, a boot of anything but the last good version is one.
  # Exit 0 when this boot is a trial (used as an ExecCondition).
  bootState = "/var/lib/treehouse/boot";
  trial = pkgs.writeShellScript "treehouse-trial" ''
    ${lib.optionalString (!tcfg.converted.promoted) "[ -e ${bootState}/promoted ] || exit 0"}
    exec ${unblessed}
  '';
  # GRUB reads ext4 without its journal: after a write to the boot partition, everything goes to its final place
  settleBoot = ''
    sync -f /boot 2>/dev/null || true
    if fsfreeze -f /boot 2>/dev/null; then fsfreeze -u /boot; fi
  '';
  # The health checks, shared by both boot loaders. Healthy = sshd listening AND reachable: Tailscale says this
  # machine is online, or the gateway answers. Runs onHealthy and exits 0 when healthy; loops otherwise (until
  # the unit's start timeout fails it).
  healthLoop = onHealthy: ''
    while true; do
      ssh_ok=no ts_ok=no lan_ok=no
      systemctl is-active --quiet sshd.service && ss -ltnH 'sport = :22' | grep -q . && ssh_ok=yes
      # listening isn't enough: a firewall that drops SSH from Tailscale and the local network would make
      # this version unreachable from outside while every local check passes
      if [ $ssh_ok = yes ]; then
        fw=0; ${firewallCheck}/bin/treehouse-firewall-check || fw=$?
        [ $fw -ne 3 ] || ssh_ok=no   # 3: SSH is dropped; anything else is not a verdict
      fi
      tailscale status --json 2>/dev/null | jq -e '.BackendState == "Running" and .Self.Online == true' >/dev/null 2>&1 && ts_ok=yes
      gw=${if cfg.gateway != null then lib.escapeShellArg cfg.gateway else "$(ip -4 route show default | awk '{print $3; exit}')"}
      [ -n "$gw" ] && ping -c1 -W2 "$gw" >/dev/null 2>&1 && lan_ok=yes
      echo "ssh=$ssh_ok tailscale=$ts_ok lan=$lan_ok gateway=''${gw:-none}"
      if [ $ssh_ok = yes ] && { [ $ts_ok = yes ] || [ $lan_ok = yes ]; }; then
        echo "healthy"
        ${onHealthy}
        exit 0
      fi
      sleep 5
    done
  '';
  firewallCheck = pkgs.runCommand "treehouse-firewall-check" { nativeBuildInputs = [ pkgs.python3 ]; } ''
    install -Dm755 ${../tools/treehouse-firewall-check} $out/bin/treehouse-firewall-check
    patchShebangs $out/bin
  '';
  bootOrder = pkgs.runCommand "treehouse-boot-order" { buildInputs = [ pkgs.python3 ]; nativeBuildInputs = [ pkgs.makeWrapper ]; } ''
    install -Dm755 ${../tools/treehouse-boot-order} $out/bin/treehouse-boot-order
    patchShebangs $out/bin
    wrapProgram $out/bin/treehouse-boot-order --prefix PATH : ${lib.makeBinPath [ config.nix.package pkgs.coreutils pkgs.systemd ]}
  '';
  gatePath = [ config.services.tailscale.package config.nix.package pkgs.coreutils pkgs.iputils pkgs.systemd
               pkgs.iproute2 pkgs.jq pkgs.gnugrep pkgs.gawk pkgs.nftables ];
  # keep the version that booted and proved healthy as "last good", outside the count of versions kept, so ten
  # quick changes can never push the last version that really booted off the boot menu
  setLastGood = sys: ''
    mkdir -p /nix/var/nix/profiles/system-profiles
    if [ "$(readlink -f ${lastGood})" != "${sys}" ]; then
      nix-env -p ${lastGood} --set "${sys}" || true
      nix-env -p ${lastGood} --delete-generations old || true
    fi
  '';
  # Keys for early-boot SSH and the rescue system that were added after the last switch (the owner account's
  # ~/.ssh/authorized_keys), refreshed by treehouse-recovery-keys; copied into each new initrd.
  runtimeKeys = "/var/lib/treehouse/recovery/authorized_keys";
  # Every common wired NIC driver, so early-boot SSH works whatever card the machine has (a few MB).
  nicModules = [ "e1000e" "e1000" "igb" "igc" "ixgbe" "r8169" "tg3" "bnx2" "bnxt_en" "atlantic"
                 "alx" "atl1c" "sky2" "8139cp" "virtio_net" "virtio_pci" "ax88179_178a" "cdc_ether" "r8152" "usbnet" ];
  # The login screen says why, long enough to be read; a restart never depends on it (at most 20 s, failures ignored).
  sayWhy = why: "-${pkgs.coreutils}/bin/timeout 20 ${pkgs.writeShellScript "treehouse-say-why" ''
    export PATH=${lib.makeBinPath [ pkgs.util-linux pkgs.coreutils ]}
    ${tcfg.package}/lib/sharedbox/treehouse-screen restarting "$1" && sleep 10
  ''} ${why}";
  watchdogModules = [ "lpc_ich" "i2c_i801" "iTCO_wdt" "sp5100_tco" ];
in
{
  options.services.treehouse.recovery = {
    enable = mkEnableOption "boot counting, watchdog, deadlines and early-boot SSH" // { default = true; };
    tries = mkOption { type = types.int; default = 3; description = "Boots a new version gets to prove itself."; };
    generations = mkOption {
      type = types.int;
      default = 10;
      description = "System versions kept in the boot menu (and in the store). Setup lowers it on small EFI partitions.";
    };
    healthTimeout = mkOption { type = types.str; default = "10min"; description = "How long the health gate keeps checking before a trial boot counts as failed."; };
    gateJobTimeout = mkOption { type = types.str; default = "20min"; description = "On a trial boot, reboot if the health gate hasn't started by then."; };
    initrdDeadline = mkOption { type = types.str; default = "20min"; description = "The initrd must hand over within this time or the machine reboots."; };
    emergencyTimeout = mkOption { type = types.str; default = "10min"; description = "How long an emergency shell waits for a person before rebooting."; };
    gateway = mkOption {
      type = types.nullOr types.str;
      default = null;
      description = "Address the health gate pings when Tailscale is down. Default: the default route's gateway at the time of the check.";
    };
    crashLogInRam = mkOption {
      type = types.bool;
      default = grubMode;
      description = "Keep a kernel crash's last lines in 2 MB of RAM that a restart (not a power cut) leaves alone: for machines without UEFI, whose firmware can't store them.";
    };
    initrdSsh = {
      enable = mkEnableOption "SSH during early boot (port 2222)" // { default = true; };
      port = mkOption { type = types.port; default = 2222; };
      hostKey = mkOption {
        type = types.str;
        default = "/var/lib/treehouse/initrd/ssh_host_ed25519_key";
        description = "The initrd's own SSH host key (it is copied to the EFI partition, so it is not the machine's real host key). Made on the first switch if missing.";
      };
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) (lib.mkMerge [
    {
      # ---------- the hardware watchdog ----------
      boot.kernelModules = watchdogModules;
      boot.initrd.kernelModules = watchdogModules;
      systemd.settings.Manager = {
        RuntimeWatchdogSec = "60s";
        RebootWatchdogSec = "10min";
      };
      boot.initrd.systemd.settings.Manager = {
        RuntimeWatchdogSec = "60s";
        RebootWatchdogSec = "5min";
      };

      # ---------- never wait forever ----------
      boot.kernelParams = [
        "panic=10"
        "softlockup_panic=1"
        "nmi_watchdog=panic"
        "systemd.default_device_timeout_sec=60"
        "systemd.crash_action=reboot"
        "fsck.repair=yes"
      ];
      boot.initrd.systemd.services.treehouse-initrd-deadline = {
        description = "Reboot if the initrd takes too long";
        wantedBy = [ "initrd.target" ];
        conflicts = [ "initrd-switch-root.target" ];
        before = [ "initrd-switch-root.target" ];
        unitConfig = { DefaultDependencies = false; FailureAction = "reboot-force"; };
        serviceConfig = { Type = "simple"; ExecStart = "/bin/sleep infinity"; RuntimeMaxSec = cfg.initrdDeadline; };
      };
      boot.initrd.systemd.extraBin = {
        sleep = "${pkgs.coreutils}/bin/sleep";
        bootctl = "${config.systemd.package}/bin/bootctl";
        efibootmgr = "${pkgs.efibootmgr}/bin/efibootmgr";
      };
      boot.initrd.systemd.services.emergency = {
        overrideStrategy = "asDropin";
        serviceConfig.RuntimeMaxSec = cfg.emergencyTimeout;
        unitConfig.FailureAction = "reboot-force";
      };
      systemd.services.emergency = {
        overrideStrategy = "asDropin";
        serviceConfig.RuntimeMaxSec = cfg.emergencyTimeout;
        unitConfig.FailureAction = "reboot-force";
      };
      boot.kernel.sysctl = {
        "kernel.panic" = 10;
        "kernel.panic_on_oops" = 1;
        "kernel.softlockup_panic" = 1;
        "kernel.hardlockup_panic" = 1;
        # a dying disk should leave a reachable machine to copy data off, not a reboot loop
        "kernel.hung_task_panic" = 0;
      };
      # crash logs survive the reboot (efi-pstore), moved to /var/lib/systemd/pstore at the next boot
      systemd.services.systemd-pstore.wantedBy = [ "sysinit.target" ];

      # The keys early-boot SSH and the rescue system accept beyond services.treehouse.ownerKeys: the owner account's
      # ~/.ssh/authorized_keys (keys added after the last switch). Public keys only.
      systemd.services.treehouse-recovery-keys = {
        description = "treehouse: copy the owner account's SSH keys for early-boot SSH and the rescue system";
        wantedBy = [ "multi-user.target" ];
        after = [ "local-fs.target" ];
        serviceConfig.Type = "oneshot";
        path = [ pkgs.coreutils pkgs.gnugrep pkgs.util-linux pkgs.getent ];
        script = ''
          mkdir -p /var/lib/treehouse/recovery
          home=$(getent passwd ${lib.escapeShellArg tcfg.owner} | cut -d: -f6)
          [ -n "$home" ] || { echo "no home folder found for ${tcfg.owner}: their own keys would be missing" >&2; exit 1; }
          tmp=$(mktemp)
          { printf '%s\n' ${lib.escapeShellArgs tcfg.ownerKeys}
            ${lib.optionalString tcfg.ownerPasswordlessSudo ''
            # the owner can already become root, so their own key file may open root's rescue too
            [ -f "$home/.ssh/authorized_keys" ] && cat "$home/.ssh/authorized_keys"
            ''}            [ -f /root/.ssh/authorized_keys ] && cat /root/.ssh/authorized_keys
          } | grep -E '^(ssh-|ecdsa-|sk-)' | grep -v -E '(^|[ ,])(command|from)=' | sort -u > "$tmp" || true
          install -m 0644 "$tmp" ${runtimeKeys}; rm -f "$tmp"
          # the rescue system reads its keys from the EFI partition (rescue.nix); on a BIOS machine moved in place
          # from /boot/nixos (/boot/treehouse there belongs to the old system's recovery)
          esp=${lib.escapeShellArg (if grubMode then "/boot" else config.boot.loader.efi.efiSysMountPoint)}
          dir="$esp/${if grubMode then "nixos" else "treehouse"}"
          if mountpoint -q "$esp"; then
            mkdir -p "$dir"
            cp ${runtimeKeys} "$dir/authorized_keys.new" && mv "$dir/authorized_keys.new" "$dir/authorized_keys"
          fi
        '';
      };
      systemd.paths.treehouse-recovery-keys = {
        wantedBy = [ "multi-user.target" ];
        pathConfig.PathChanged = [ "/home/${tcfg.owner}/.ssh/authorized_keys" "/root/.ssh/authorized_keys" ];
      };

      # Files the bootloader install needs must exist before it runs (pre-switch checks run first): the
      # initrd host key and the runtime key list.
      system.preSwitchChecks.treehouseRecoveryFiles = ''
        if [ ! -s ${lib.escapeShellArg cfg.initrdSsh.hostKey} ]; then
          mkdir -p "$(dirname ${lib.escapeShellArg cfg.initrdSsh.hostKey})"
          ${pkgs.openssh}/bin/ssh-keygen -q -t ed25519 -N "" -C "treehouse-initrd" -f ${lib.escapeShellArg cfg.initrdSsh.hostKey} </dev/null
        fi
        if [ ! -e ${runtimeKeys} ]; then
          mkdir -p "$(dirname ${runtimeKeys})"
          ${if tcfg.ownerKeys == [ ] then ": >" else "printf '%s\\n' ${lib.escapeShellArgs tcfg.ownerKeys} >"} ${runtimeKeys}
          chmod 0644 ${runtimeKeys}
        fi
        true
      '';
    }

    # ---------- early-boot SSH ----------
    (lib.mkIf cfg.initrdSsh.enable {
      boot.initrd.availableKernelModules = nicModules;
      boot.initrd.network = {
        enable = true;
        ssh = {
          enable = true;
          port = cfg.initrdSsh.port;
          hostKeys = [ cfg.initrdSsh.hostKey ];
          # a placeholder keeps nixpkgs' "at least one key" check happy when the owner has no declared keys;
          # the real list comes from the runtime file below
          authorizedKeys = if tcfg.ownerKeys != [ ] then tcfg.ownerKeys
            else [ "# keys come from /root/.ssh/authorized_keys2" ];
        };
      };
      boot.initrd.secrets."/root/.ssh/authorized_keys2" = runtimeKeys;
      boot.initrd.systemd.network = {
        enable = true;
        networks."10-wired" = {
          matchConfig.Type = "ether";
          networkConfig = { DHCP = "yes"; IPv6AcceptRA = true; LinkLocalAddressing = "yes"; IPv6LinkLocalAddressGenerationMode = "eui64"; };
          dhcpV4Config.ClientIdentifier = "mac";
        };
      };
      boot.initrd.network.flushBeforeStage2 = true;
    })

    # ---------- boot counting + health gate (UEFI with systemd-boot) ----------
    (lib.mkIf sdboot {
      boot.loader.systemd-boot = {
        editor = false;
        configurationLimit = cfg.generations;
        bootCounting = { enable = true; tries = cfg.tries; };
        # after a version that fails comes the one that really started last, not the others installed since then
        extraInstallCommands = ''
          ${bootOrder}/bin/treehouse-boot-order menu ${lib.escapeShellArg config.boot.loader.efi.efiSysMountPoint} "$1" ${toString cfg.tries} \
            || echo "boot-order: couldn't put the last good version next; every version keeps its tries" >&2
        '';
      };
      boot.loader.timeout = lib.mkDefault 3;
      # runs before the menu is written
      system.preSwitchChecks.treehouseLastGood = ''
        case "''${2:-}" in switch|boot) ${bootOrder}/bin/treehouse-boot-order proven || true ;; esac
      '';

      # Healthy = sshd listening AND reachable: Tailscale says this machine is online, or the gateway answers.
      # An internet outage alone must not roll back a good version; a version with dead networking must not be
      # blessed. boot-complete.target (so this gate) only exists on counted (trial) boots.
      systemd.services.treehouse-health-gate = {
        description = "treehouse health gate (blesses this boot when the machine is reachable)";
        requiredBy = [ "boot-complete.target" ];
        before = [ "boot-complete.target" ];
        wants = [ "network-online.target" ];
        after = [ "network-online.target" "sshd.service" "tailscaled.service" "multi-user.target" ];
        path = gatePath;
        serviceConfig = { Type = "oneshot"; RemainAfterExit = true; TimeoutStartSec = cfg.healthTimeout; };
        unitConfig = {
          OnFailure = [ "treehouse-trial-reboot.service" ];
          JobTimeoutSec = cfg.gateJobTimeout;
          JobTimeoutAction = "reboot";
        };
        script = healthLoop ''
          # the version that started, never the current one: a switch runs this gate again for a version that hasn't
          ${setLastGood "$(readlink -f /run/booted-system)"}
          rm -f ${config.boot.loader.efi.efiSysMountPoint}/treehouse/rescue-resets
        '';
      };
      # systemd-bless-boot runs once per boot: it renames the booted entry from nixos-X+N-M.conf to nixos-X.conf.
      # A switch that changes its unit would restart it, and the second run fails ("Can't find boot counter source
      # file"; the file was already renamed, or replaced by the new version's entries), leaving a failed unit on a
      # healthy machine. Blessing is per boot, never per switch.
      systemd.services.systemd-bless-boot.restartIfChanged = false;
      # A switch also starts the active targets again, which pulls a bless-boot that isn't active (failed, or reset)
      # back in, and later switches can delete the booted entry altogether (pruned, or replaced by the last-good
      # profile's entry). Then there is nothing left to bless and systemd-bless-boot fails. Skip it, cleanly, when
      # the counted entry this boot started from no longer exists on the ESP.
      systemd.services.systemd-bless-boot.serviceConfig.ExecCondition = "${pkgs.writeShellScript "treehouse-bless-condition" ''
        v=$(${pkgs.coreutils}/bin/tail -c +5 ${bootCountVar} 2>/dev/null | ${pkgs.coreutils}/bin/tr -d '\000' | ${pkgs.coreutils}/bin/tr '\\' /)
        [ -n "$v" ] || exit 0
        [ -e ${lib.escapeShellArg config.boot.loader.efi.efiSysMountPoint}"$v" ] && exit 0
        echo "the counted entry $v is gone (blessed earlier, or removed by a later switch): nothing to bless"
        exit 1
      ''}";
      systemd.services.treehouse-trial-reboot = {
        description = "Reboot a trial boot that failed its health gate";
        unitConfig.ConditionPathExists = bootCountVar;
        serviceConfig = {
          Type = "oneshot";
          # the EFI variable stays after blessing; never reboot a boot that has been blessed
          ExecCondition = "${pkgs.bash}/bin/sh -c '! ${pkgs.systemd}/bin/systemctl -q is-active boot-complete.target'";
          ExecStartPre = sayWhy "health-gate";
          ExecStart = "${pkgs.systemd}/bin/systemctl reboot";
        };
      };
    })

    # ---------- the last lines of a kernel crash, kept over the restart (/var/lib/systemd/pstore) ----------
    # UEFI machines keep them in the firmware by themselves.
    (lib.mkIf cfg.crashLogInRam {
      boot.kernelParams = [ "reserve_mem=2M:4096:treehouse" "ramoops.mem_name=treehouse" "ramoops.record_size=0x20000"
                            "ramoops.max_reason=2" "ramoops.ecc=1" ];
      boot.initrd.kernelModules = [ "ramoops" ];   # before systemd-pstore looks for something to keep
    })

    # ---------- the same on a legacy-BIOS machine moved in place (the old GRUB counts boots) ----------
    # The old system's GRUB counts every normal boot in grubenv th_try (01_treehouse-fallback) and NixOS's
    # entries.cfg picks by it once promoted: 1 the current version, 2 the last good one, 3 the old system, 4 the
    # old system's rescue stage. Every loader failure reboots (GRUB's fallback can't name ids). So:
    #  - a trial boot (every boot before promotion; after it, any version but the last good one) has to pass the
    #    health gate, which blesses it, within gateJobTimeout, or it reboots: before promotion into the old system
    #    (next_entry was used up), after it into the next stage;
    #  - a promoted boot of the last good version clears th_try once it is up (multi-user), healthy or not: an
    #    internet outage never rolls a known-good version back (the rule Ubuntu's own boot-ok follows); not up
    #    within gateJobTimeout, it reboots and the counter moves on;
    #  - a boot of the last good version that GRUB chose because the current one failed (treehouse.grub=fallback)
    #    records the current one as bad, so later boots go straight to the good one until a new version is
    #    installed.
    (lib.mkIf grubMode {
      systemd.services.treehouse-grub-once = {
        description = "treehouse: GRUB's one-time entry is used up; is GRUB counting boots?";
        wantedBy = [ "multi-user.target" ];
        after = [ "boot.mount" ];
        before = [ "multi-user.target" ];
        unitConfig.RequiresMountsFor = "/boot";
        path = [ pkgs.coreutils pkgs.gnugrep pkgs.grub2 pkgs.util-linux ];
        serviceConfig = { Type = "oneshot"; RemainAfterExit = true; };
        script = ''
          mountpoint -q /boot && [ -f ${grubenv} ] || { echo "no grubenv on /boot"; exit 0; }
          if grub-editenv ${grubenv} list | grep -q '^next_entry=.'; then
            # GRUB clears it as it boots it; if it didn't, every restart would boot that entry again uncounted
            grub-editenv ${grubenv} unset next_entry || echo "couldn't clear next_entry"
            ${settleBoot}
            echo "next_entry was still set: cleared"
          fi
          mkdir -p ${bootState}
          if [ -e ${bootState}/promoted ] && grep -qw 'treehouse.once=' /proc/cmdline \
              && grep -qw 'treehouse.try=' /proc/cmdline; then
            echo "GRUB is not counting boots (th_try empty on a normal boot): a failing version would not fall back"
            date -Is > ${bootState}/not-counting
          else
            rm -f ${bootState}/not-counting
          fi
        '';
      };
      systemd.services.treehouse-health-gate = {
        description = "treehouse health gate (blesses this boot when the machine is reachable)";
        wantedBy = [ "multi-user.target" ];
        wants = [ "network-online.target" ];
        after = [ "network-online.target" "sshd.service" "tailscaled.service" "multi-user.target" "boot.mount" ];
        path = gatePath ++ [ pkgs.grub2 pkgs.util-linux ];
        serviceConfig = { Type = "oneshot"; RemainAfterExit = true; TimeoutStartSec = cfg.healthTimeout; };
        unitConfig.OnFailure = [ "treehouse-trial-reboot.service" ];
        script = healthLoop ''
          booted=$(readlink -f /run/booted-system)
          mkdir -p ${bootState}
          echo "$(date -Is) $booted" >> ${bootState}/healthy.log
          if [ "$(readlink -f ${lastGood} 2>/dev/null)" != "$booted" ]; then
            ${setLastGood "$booted"}
            if mountpoint -q /boot && [ -f ${grubenv} ]; then
              grub-editenv ${grubenv} unset th_try || echo "couldn't clear th_try in ${grubenv}"
              grub-editenv ${grubenv} unset recordfail || true
              ${settleBoot}
            fi
            /run/current-system/sw/bin/treehouse-grub-entries --config /etc/treehouse/grub-entries.json || true
            echo "blessed $booted"
          fi
        '';
      };
      systemd.services.treehouse-trial-reboot = {
        description = "Reboot a trial boot that failed its health gate";
        serviceConfig = {
          Type = "oneshot";
          ExecCondition = "${trial}";
          ExecStartPre = sayWhy "health-gate";
          ExecStart = "${pkgs.systemd}/bin/systemctl reboot";
        };
      };
      systemd.services.treehouse-boot-ok = {
        description = "treehouse: the last good version is up (clears the boot counter; records a version that failed)";
        wantedBy = [ "multi-user.target" ];
        after = [ "multi-user.target" "boot.mount" ];
        path = [ pkgs.coreutils pkgs.gnugrep pkgs.grub2 pkgs.util-linux ];
        serviceConfig = { Type = "oneshot"; RemainAfterExit = true; };
        script = ''
          if ${trial}; then echo "a trial boot: the health gate decides"; exit 0; fi
          booted=$(readlink -f /run/booted-system)
          if mountpoint -q /boot && [ -f ${grubenv} ]; then
            grub-editenv ${grubenv} unset th_try || echo "couldn't clear th_try in ${grubenv}"
            grub-editenv ${grubenv} unset recordfail || true
            ${settleBoot}
          fi
          default=$(readlink -f /nix/var/nix/profiles/system)
          if grep -qw 'treehouse.grub=fallback' /proc/cmdline && [ "$default" != "$booted" ]; then
            mkdir -p ${bootState}
            echo "$default" > ${bootState}/bad-default
            echo "the current version ($default) failed to boot; the last good one boots until a new version is installed"
            /run/current-system/sw/bin/treehouse-grub-entries --config /etc/treehouse/grub-entries.json || true
          fi
        '';
      };
      # every boot has a deadline: a trial boot must pass the health gate, any other must come up
      systemd.timers.treehouse-trial-deadline = {
        description = "Reboot a boot that hasn't come up (or passed the health gate, on a trial) in time";
        wantedBy = [ "sysinit.target" ];
        unitConfig.DefaultDependencies = false;
        timerConfig = { OnActiveSec = cfg.gateJobTimeout; AccuracySec = "10s"; };
      };
      systemd.services.treehouse-trial-deadline = {
        description = "Reboot a boot that hasn't come up within ${cfg.gateJobTimeout}";
        unitConfig.DefaultDependencies = false;
        serviceConfig.Type = "oneshot";
        path = [ pkgs.systemd ];
        script = ''
          if ${trial}; then
            systemctl -q is-active treehouse-health-gate.service && exit 0
            echo "the health gate hasn't passed within ${cfg.gateJobTimeout}: rebooting"
          else
            systemctl -q is-active treehouse-boot-ok.service && exit 0
            echo "this boot hasn't come up within ${cfg.gateJobTimeout}: rebooting"
          fi
          ${lib.removePrefix "-" (sayWhy "deadline")} || true
          systemctl reboot
        '';
      };
    })
  ]);
}
