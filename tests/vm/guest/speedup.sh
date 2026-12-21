#!/bin/sh
# vmlab: make the lab VMs boot faster without changing what the scenarios test. GRUB, the initramfs, the hardware
# watchdog, sshd, systemd-networkd/netplan and ufw stay exactly as on the real machines; only services a server
# with nobody at it doesn't need at boot are masked, and the "network online" wait is skipped (nothing in the
# scenarios needs it; the real machines' own wait is bounded too). Idempotent.
for u in snapd.service snapd.socket snapd.seeded.service snapd.apparmor.service ModemManager.service \
         udisks2.service apport.service fwupd.service fwupd-refresh.timer multipathd.service multipathd.socket \
         motd-news.timer apt-daily.timer apt-daily-upgrade.timer man-db.timer e2scrub_reap.service \
         systemd-networkd-wait-online.service plymouth-quit-wait.service pollinate.service; do
    systemctl mask "$u" > /dev/null 2>&1 || true
done
echo "vmlab speed-up: masked services that don't affect the scenarios"
