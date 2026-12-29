{ config, lib, pkgs, modulesPath, ... }:
# The rescue system: a small NixOS that runs from RAM (docs/nixos.md 3.2). It is the same for every machine:
#  - SSH as root, with the keys in /treehouse/authorized_keys on the EFI partition (written by the machine at
#    every switch and whenever the owner account's keys change; public keys only);
#  - DHCP and a fixed MAC-derived link-local address on every wired port; Tailscale with the machine's identity;
#    SSH only from private networks and Tailscale;
#  - the hardware watchdog;
#  - disk, filesystem and restore tools;
#  - it reboots itself after 30 minutes unless someone signs in and runs `touch /run/treehouse-claimed`, so a
#    rescue boot nobody needed ends in the normal boot again.
let
  nicModules = [ "e1000e" "e1000" "igb" "igc" "ixgbe" "r8169" "tg3" "bnx2" "bnxt_en" "atlantic" "alx" "atl1c"
                 "sky2" "8139cp" "virtio_net" "ax88179_178a" "cdc_ether" "r8152" ];
in
{
  # netboot.nix builds kernel + initrd with the store inside (squashfs); minimal.nix drops docs and extras.
  # Not the installer profile: no nix, no passwordless accounts, no firmware blobs (~100 MB instead of ~560 MB).
  imports = [ "${modulesPath}/installer/netboot/netboot.nix" "${modulesPath}/profiles/minimal.nix"
              "${modulesPath}/profiles/perlless.nix" ];

  networking.hostName = "treehouse-rescue";
  system.stateVersion = "26.11";
  nix.enable = false;
  # netboot registers its store in a Nix database at boot; without Nix there is nothing to register
  systemd.services.register-nix-paths.enable = lib.mkForce false;
  boot.initrd.availableKernelModules = nicModules ++ [ "ahci" "nvme" "xhci_pci" "ehci_pci" "usb_storage" "usbhid"
    "sd_mod" "sr_mod" "virtio_pci" "virtio_blk" "virtio_scsi" "uas" ];

  netboot.squashfsCompression = "zstd -Xcompression-level 19";

  services.openssh = {
    enable = true;
    settings = { PasswordAuthentication = false; KbdInteractiveAuthentication = false; PermitRootLogin = "prohibit-password"; };
  };
  users.users.root.hashedPassword = "!";
  users.mutableUsers = false;
  users.allowNoPasswordLogin = true;   # keys come from the EFI partition at boot (treehouse-rescue-keys)

  # Tailscale with this machine's own identity, read-only from its disk: the rescue system is reachable the same
  # way the machine is, not only over the local network. Only one of the two ever runs (this one runs from RAM
  # while the machine's system is down), and the copy in RAM is never written back.
  services.tailscale = { enable = true; extraDaemonFlags = [ "--state=/run/treehouse-ts/tailscaled.state" ]; };
  systemd.services.tailscaled = {
    after = [ "treehouse-rescue-keys.service" ];
    unitConfig.ConditionPathExists = "/run/treehouse-ts/tailscaled.state";
  };
  networking.firewall.trustedInterfaces = [ "tailscale0" ];

  systemd.services.treehouse-rescue-keys = {
    description = "Take the SSH keys from the EFI partition";
    wantedBy = [ "multi-user.target" ];
    before = [ "sshd.service" ];
    after = [ "systemd-udev-settle.service" "local-fs.target" ];
    path = with pkgs; [ util-linux coreutils gnugrep gawk lvm2 systemd ];
    serviceConfig = { Type = "oneshot"; RemainAfterExit = true; StandardOutput = "journal+console"; };
    script = ''
      mkdir -p /root/.ssh /run/treehouse-esp
      chmod 700 /root/.ssh
      for i in $(seq 30); do
        for dev in $(lsblk -nrpo NAME,PARTTYPE | awk 'tolower($2)=="c12a7328-f81f-11d2-ba4b-00a0c93ec93b"{print $1}'); do
          if mount -o ro "$dev" /run/treehouse-esp 2>/dev/null; then
            if [ -s /run/treehouse-esp/treehouse/authorized_keys ]; then
              grep -E '^(ssh-|ecdsa-|sk-)' /run/treehouse-esp/treehouse/authorized_keys >> /root/.ssh/authorized_keys
            fi
            umount /run/treehouse-esp
          fi
        done
        [ -s /root/.ssh/authorized_keys ] && break
        # a legacy-BIOS machine moved in place keeps them on its /boot partition, in nixos/authorized_keys
        for dev in $(lsblk -nrpo NAME,FSTYPE | awk '$2=="ext4"||$2=="ext2"||$2=="xfs"{print $1}'); do
          if mount -o ro "$dev" /run/treehouse-esp 2>/dev/null; then
            if [ -s /run/treehouse-esp/nixos/authorized_keys ] && [ -f /run/treehouse-esp/nixos/grub/entries.cfg ]; then
              grep -E '^(ssh-|ecdsa-|sk-)' /run/treehouse-esp/nixos/authorized_keys >> /root/.ssh/authorized_keys
            fi
            umount /run/treehouse-esp
          fi
        done
        [ -s /root/.ssh/authorized_keys ] && break
        sleep 2
      done
      # the machine's Tailscale identity, read-only (see tailscaled above); its root may be on LVM
      vgchange -ay --sysinit >/dev/null 2>&1 || true
      udevadm settle --timeout=20 2>/dev/null || true
      mkdir -p /run/treehouse-root /run/treehouse-ts; chmod 700 /run/treehouse-ts
      for dev in $(lsblk -nrpo NAME,FSTYPE | awk '$2=="ext4"||$2=="xfs"||$2=="btrfs"{print $1}'); do
        mount -o ro "$dev" /run/treehouse-root 2>/dev/null || continue
        # a machine moved in place has two copies (the old system's, NixOS's): the one used last
        newest=$(ls -t /run/treehouse-root/var/lib/tailscale/tailscaled.state \
                   /run/treehouse-root/nixos/var/lib/tailscale/tailscaled.state 2>/dev/null | head -n1)
        if [ -n "$newest" ] && [ -s "$newest" ] && [ ! -e /run/treehouse-ts/tailscaled.state ]; then
          cp "$newest" /run/treehouse-ts/tailscaled.state
        fi
        umount /run/treehouse-root
      done
      sort -u -o /root/.ssh/authorized_keys /root/.ssh/authorized_keys 2>/dev/null || true
      chmod 600 /root/.ssh/authorized_keys 2>/dev/null || true
      echo "keys: $(wc -l < /root/.ssh/authorized_keys 2>/dev/null || echo 0)"
    '';
  };

  systemd.services.treehouse-rescue-deadman = {
    description = "Reboot the rescue system unless someone claims it (touch /run/treehouse-claimed) within 30 minutes";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = { Type = "simple"; StandardOutput = "journal+console"; };
    path = with pkgs; [ util-linux coreutils gnugrep gawk gnused ];
    script = ''
      wait=1800   # treehouse.rescue_wait=SECONDS on the command line changes it (tests)
      for w in $(cat /proc/cmdline); do case $w in treehouse.rescue_wait=*) wait=''${w#*=} ;; esac; done
      for i in $(seq $((wait / 10))); do
        [ -e /run/treehouse-claimed ] && { echo "claimed"; exit 0; }
        sleep 10
      done
      echo "not claimed within 30 minutes: rebooting"
      # If every NixOS version had used up its tries (that is how this boot came about), give the newest ones one
      # more try each: the cause may have been temporary (a network or disk that is back). At most 3 times in a
      # row; the machine clears the count when a boot is blessed (recovery.nix).
      mkdir -p /run/treehouse-esp
      for dev in $(lsblk -nrpo NAME,PARTTYPE | awk 'tolower($2)=="c12a7328-f81f-11d2-ba4b-00a0c93ec93b"{print $1}'); do
        mount "$dev" /run/treehouse-esp 2>/dev/null || continue
        e=/run/treehouse-esp/loader/entries
        n=$(cat /run/treehouse-esp/treehouse/rescue-resets 2>/dev/null || echo 0)
        if [ -d "$e" ] && [ "$n" -lt 3 ] && ls "$e" | grep -q '^nixos-.*+0-[1-9][0-9]*\.conf$' \
            && ! ls "$e" | grep '^nixos-' | grep -v '^nixos-zz-rescue' | grep -qv '+0-[0-9]*\.conf$'; then
          # (+0-0 never had a try: replaced before it was started, treehouse-boot-order)
          for f in $(ls "$e" | grep '^nixos-.*+0-[1-9][0-9]*\.conf$' | sort -rV | head -3); do
            mv "$e/$f" "$e/$(echo "$f" | sed 's/+0-[0-9]*\.conf$/+1-0.conf/')"
          done
          mkdir -p /run/treehouse-esp/treehouse
          echo $((n + 1)) > /run/treehouse-esp/treehouse/rescue-resets
          echo "gave the newest versions another try ($((n + 1)) of 3)"
        fi
        sync; umount /run/treehouse-esp
      done
      systemctl reboot || ${pkgs.systemd}/bin/systemctl reboot --force --force
    '';
  };

  networking.useNetworkd = true;
  networking.useDHCP = false;
  systemd.network.networks."10-wired" = {
    matchConfig.Type = "ether";
    networkConfig = { DHCP = "yes"; IPv6AcceptRA = true; LinkLocalAddressing = "yes"; IPv6LinkLocalAddressGenerationMode = "eui64"; };
    dhcpV4Config.ClientIdentifier = "mac";
  };
  # nothing listens but sshd (and tailscaled); SSH from private networks and over Tailscale only
  networking.firewall = {
    enable = true;
    extraInputRules = ''
      ip saddr { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16 } tcp dport 22 accept
      ip6 saddr { fe80::/10, fd00::/8 } tcp dport 22 accept
    '';
  };
  networking.nftables.enable = true;
  services.openssh.openFirewall = false;

  boot.kernelModules = nicModules ++ [ "lpc_ich" "i2c_i801" "iTCO_wdt" "sp5100_tco" "dm_mod" ];
  boot.initrd.kernelModules = [ "lpc_ich" "i2c_i801" "iTCO_wdt" "sp5100_tco" ];
  systemd.settings.Manager = { RuntimeWatchdogSec = "60s"; RebootWatchdogSec = "5min"; };
  boot.kernelParams = [ "panic=10" "softlockup_panic=1" "nmi_watchdog=panic" ];

  environment.systemPackages = with pkgs; [
    rsync zstd pv parted gptfdisk e2fsprogs dosfstools efibootmgr smartmontools tmux pciutils
  ];
  # into the system on the drive, to change its configuration (perlless.nix leaves the installer's tools out)
  system.tools.nixos-enter.enable = true;
  documentation.enable = false;
}
