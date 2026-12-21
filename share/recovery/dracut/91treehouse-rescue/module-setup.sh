#!/bin/bash
# treehouse remote recovery, stage 5 (docs/recovery.md): an initramfs that brings up the network (cable, and Wi-Fi
# when the machine uses treehouse's Wi-Fi config) and a recovery SSH server, and never mounts the real system, so
# another treehouse machine can repair a disk, a package or a config that keeps every other stage from starting.
# Only in treehouse's generic images (/boot/treehouse, 0600), built with `dracut --add treehouse-rescue`.

check() {
    return 255
}

depends() {
    echo systemd systemd-networkd treehouse
    return 0
}

install() {
    local conf=/etc/sharedbox/recovery
    [[ -f $conf/ssh_host_ed25519_key && -f $conf/initrd_authorized_keys ]] || return 1
    # the image holds a host key and maybe the Wi-Fi password: never on a filesystem without permissions (FAT)
    [[ $(findmnt -no FSTYPE --target /boot) == vfat ]] && return 1
    inst_multiple /usr/sbin/sshd ip ss mount umount lsblk blkid fsck e2fsck chroot mkdir rm ls cat less \
        sync reboot poweroff systemctl journalctl grep sed awk df du dmesg
    inst_multiple -o /usr/lib/openssh/sshd-session /usr/lib/openssh/sshd-auth /usr/lib/openssh/sftp-server \
        lvm vgchange cryptsetup fsck.ext4 fsck.vfat fsck.xfs xfs_repair btrfs mkfs.vfat \
        nano vi wpa_supplicant iw rfkill ping
    inst_simple "$conf/ssh_host_ed25519_key" /etc/ssh/treehouse/ssh_host_ed25519_key
    chmod 600 "$initdir/etc/ssh/treehouse/ssh_host_ed25519_key"
    inst_simple "$conf/initrd_authorized_keys" /etc/ssh/treehouse/authorized_keys
    inst_simple "$conf/initrd_sshd_config" /etc/ssh/treehouse/sshd_config
    inst_script "$moddir/treehouse-rescue-login.sh" /usr/lib/treehouse/treehouse-rescue-login.sh
    inst_script "$moddir/treehouse-rescue-wifi.sh" /usr/lib/treehouse/treehouse-rescue-wifi.sh
    inst_simple "$moddir/90-treehouse-rescue.network" /etc/systemd/network/90-treehouse-rescue.network
    inst_simple "$moddir/treehouse-initrd-rescue.target" "$systemdsystemunitdir/treehouse-initrd-rescue.target"
    inst_simple "$moddir/treehouse-rescue-sshd.service" "$systemdsystemunitdir/treehouse-rescue-sshd.service"
    inst_simple "$moddir/treehouse-rescue-wifi.service" "$systemdsystemunitdir/treehouse-rescue-wifi.service"
    if [[ -f /etc/sharedbox/wifi/wpa_supplicant.conf ]]; then
        inst_simple /etc/sharedbox/wifi/wpa_supplicant.conf /etc/treehouse/wpa_supplicant.conf
        chmod 600 "$initdir/etc/treehouse/wpa_supplicant.conf"
    fi
    # drivers for the network ports this machine has now (cable and Wi-Fi), with their firmware
    local d m
    for d in /sys/class/net/*/device/driver/module; do
        [[ -e $d ]] || continue
        m=$(basename "$(readlink -f "$d")")
        hostonly='' instmods "$m"
    done
    # sshd's privilege separation user, and a root shell
    grep -q '^sshd:' "$initdir/etc/passwd" 2> /dev/null || echo 'sshd:x:105:65534::/run/sshd:/usr/sbin/nologin' >> "$initdir/etc/passwd"
    grep -q '^root:' "$initdir/etc/passwd" 2> /dev/null || echo 'root:x:0:0:root:/root:/bin/bash' >> "$initdir/etc/passwd"
    grep -q '^root:' "$initdir/etc/shadow" 2> /dev/null || echo 'root:*:1::::::' >> "$initdir/etc/shadow"
    chmod 600 "$initdir/etc/shadow"
    mkdir -p "$initdir/root"
    echo "treehouse startup-image rescue: the real system is not mounted. Its disks: lsblk -f. Mount the root at
/sysroot (mount /dev/... /sysroot), fix, then: reboot" > "$initdir/etc/motd"
}
