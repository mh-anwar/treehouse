#!/bin/bash
# Runs as root on a freshly built target's first boot (its own firmware, its own disk). Makes it look like a
# fleet machine: Ubuntu-default (hostonly) dracut initramfs, bootloader registered with the firmware,
# ufw, keys-only sshd, systemd hardware watchdog, swap file like a server install.
# Env: VMLAB_VARIANT=uefi|bios, LAN_CIDR (not VARIANT: console-setup reads that one)
set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
log() { echo "[finalize $VMLAB_VARIANT] $*"; }

log "swap file (/swap.img, like a server install)"
if [ ! -e /swap.img ]; then
  fallocate -l 512M /swap.img && chmod 600 /swap.img && mkswap -q /swap.img
  echo "/swap.img none swap sw 0 0" >> /etc/fstab
  swapon /swap.img
fi

log "sshd: keys only"
cat > /etc/ssh/sshd_config.d/10-vmlab-keys-only.conf <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
EOF
sshd -t

log "systemd hardware watchdog (RuntimeWatchdogSec=60s), set up the way the fleet does it"
# The same three files the fleet's tune step writes, with QEMU's i6300esb in place of the boards' iTCO_wdt.
# Ubuntu blacklists every watchdog driver and systemd-modules-load honours that, hence the `install` override.
mkdir -p /etc/systemd/system.conf.d
cat > /etc/systemd/system.conf.d/60-watchdog.conf <<'EOF'
[Manager]
RuntimeWatchdogSec=60s
RebootWatchdogSec=5min
EOF
echo i6300esb > /etc/modules-load.d/watchdog.conf
echo "install i6300esb /sbin/modprobe --ignore-install i6300esb" > /etc/modprobe.d/zz-watchdog-allow.conf
modprobe i6300esb
ls -l /dev/watchdog0
# Lab-only: on the boards iTCO_wdt is up before systemd's first transaction ends; i6300esb is a plain PCI device
# whose udev/modules-load autoload still hits Ubuntu's blacklist ("deny-listed (by kmod)"), so systemd would
# never arm it. Loading it from the initramfs (explicit modprobe, no blacklist) gives the same early watchdog.
echo 'force_drivers+=" i6300esb "' > /etc/dracut.conf.d/90-vmlab-watchdog.conf

log "harness-only root console on ttyS1 (QEMU chardev console.sock); never on the real machines"
mkdir -p /etc/systemd/system/serial-getty@ttyS1.service.d
cat > /etc/systemd/system/serial-getty@ttyS1.service.d/vmlab-autologin.conf <<'EOF'
# vmlab harness-only: autologin root on the second serial port so tests can inspect a VM whose network is broken.
[Service]
ExecStart=
ExecStart=-/sbin/agetty --autologin root --noclear --keep-baud 115200 %I $TERM
EOF
systemctl enable serial-getty@ttyS1.service

log "ufw: default deny incoming, allow tailscale0 (fleet rule), plus the harness rule"
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow in on tailscale0 comment 'fleet: tailscale only' >/dev/null
# HARNESS-ONLY rule: the host reaches the VM through QEMU's user-mode NIC (mgmt0). Real machines don't have it.
ufw allow in on mgmt0 to any port 22 proto tcp comment 'vmlab harness-only: host ssh via mgmt0' >/dev/null
ufw --force enable >/dev/null
rm -f /etc/ufw/*.rules.[0-9]* 2>/dev/null || true
ufw status verbose

log "bootloader registered with this machine's firmware"
if [ "$VMLAB_VARIANT" = uefi ]; then
  echo "grub-efi-amd64 grub2/update_nvram boolean true" | debconf-set-selections
  grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=ubuntu --uefi-secure-boot
  efibootmgr | head -8
else
  echo "grub-pc grub-pc/install_devices multiselect /dev/disk/by-id/virtio-vmlab-root" | debconf-set-selections
  grub-install --target=i386-pc /dev/disk/by-id/virtio-vmlab-root
fi

log "initramfs with Ubuntu's dracut defaults (hostonly) for every kernel"
dracut --force --regenerate-all
for i in /boot/initrd.img-*; do
  echo "$i: $(stat -c %s "$i") bytes"; lsinitrd "$i" | grep -o 'devexists[^ ]*' | sort -u || true
done
update-grub 2>&1 | tail -2

log "cloud-init stays disabled (it ran once, in the builder)"
touch /etc/cloud/cloud-init.disabled
systemctl is-enabled cloud-init.service 2>/dev/null || true

apt-get clean
rm -rf /var/lib/apt/lists/* /var/log/journal/*/* /root/.bash_history
fstrim -av >/dev/null 2>&1 || true
log "done"
