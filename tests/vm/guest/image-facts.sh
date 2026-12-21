#!/bin/bash
# Prints the facts about a guest image that matter for boot-safety tests. Runs as root, read-only.
section() { printf '\n=== %s ===\n' "$1"; }
section "os"; grep -E '^(PRETTY_NAME|VERSION_CODENAME)=' /etc/os-release; uname -r
section "kernels in /boot"; ls -la /boot
section "block devices"; lsblk -o NAME,SIZE,TYPE,FSTYPE,LABEL,UUID,PARTUUID,MOUNTPOINTS
section "fstab"; cat /etc/fstab
section "cmdline"; cat /proc/cmdline
section "firmware"; [ -d /sys/firmware/efi ] && echo UEFI || echo BIOS
command -v efibootmgr >/dev/null && efibootmgr -v 2>/dev/null
section "ESP"; find /boot/efi -maxdepth 3 -type f 2>/dev/null | sort
for f in /boot/efi/EFI/ubuntu/grub.cfg; do [ -f "$f" ] && { echo "--- $f"; cat "$f"; }; done
section "initramfs generator"
dpkg-query -W -f='${Package} ${Version} ${Status}\n' dracut dracut-core dracut-install initramfs-tools \
  initramfs-tools-core grub-common grub-efi-amd64 grub-efi-amd64-signed grub-efi-amd64-bin grub-pc grub-pc-bin \
  shim-signed systemd netplan.io ufw openssh-server lvm2 cloud-init linux-generic linux-virtual \
  linux-image-generic linux-image-virtual 2>/dev/null
ls /etc/dracut.conf.d /usr/lib/dracut/dracut.conf.d 2>/dev/null
for f in /etc/dracut.conf /etc/dracut.conf.d/*.conf /usr/lib/dracut/dracut.conf.d/*.conf; do
  [ -f "$f" ] && { echo "--- $f"; grep -v '^\s*#' "$f" | grep -v '^\s*$'; }
done
section "initrd hostonly waits (devexists)"
for i in /boot/initrd.img-*; do
  [ -f "$i" ] || continue
  echo "--- $i ($(stat -c %s "$i") bytes)"
  if command -v lsinitrd >/dev/null; then
    lsinitrd "$i" 2>/dev/null | grep -E 'devexists|hostonly|dracut-[0-9]|Arguments' | head -20
    lsinitrd -f etc/cmdline.d/90lvm.conf "$i" 2>/dev/null; lsinitrd -f etc/fstab "$i" 2>/dev/null | head
  fi
done
section "grub defaults"; grep -v '^\s*#' /etc/default/grub | grep -v '^\s*$'; ls /etc/default/grub.d 2>/dev/null
section "grub menu"; grep -E "^\s*(menuentry|submenu)" /boot/grub/grub.cfg 2>/dev/null | cut -c1-120
section "watchdog"; ls -la /dev/watchdog* 2>/dev/null; cat /sys/class/watchdog/watchdog0/identity 2>/dev/null
systemctl show -p RuntimeWatchdogUSec -p RebootWatchdogUSec -p WatchdogDevice 2>/dev/null
section "kernel panic"; sysctl kernel.panic kernel.panic_on_oops kernel.sysrq
section "network"; ip -br link; ip -br addr; ls /etc/netplan; networkctl list --no-pager 2>/dev/null
section "ufw"; ufw status verbose 2>/dev/null
section "ssh"; systemctl is-enabled ssh.service ssh.socket 2>/dev/null; sshd -T 2>/dev/null | grep -E '^(passwordauthentication|pubkeyauthentication|permitrootlogin|kbdinteractiveauthentication) '
section "cloud-init"; ls /etc/cloud/cloud-init.disabled 2>/dev/null; cloud-init status 2>/dev/null
section "disk usage"; df -h -x tmpfs -x devtmpfs
