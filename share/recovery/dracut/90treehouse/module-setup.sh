#!/bin/bash
# treehouse remote recovery (docs/recovery.md): no startup can hang in the initramfs. Included in every initramfs
# by /etc/dracut.conf.d/90-treehouse-recovery.conf.

check() {
    # only when asked for (/etc/dracut.conf.d/90-treehouse-recovery.conf, or --add for the generic images): with 0
    # dracut would put it in every image, even with remote recovery's boot parts off
    return 255
}

depends() {
    echo systemd watchdog-modules
    return 0
}

install() {
    inst_multiple sleep sync
    inst_multiple -o systemctl
    inst_script "$moddir/treehouse-initrd-deadline.sh" /usr/lib/treehouse/treehouse-initrd-deadline.sh
    inst_simple "$moddir/treehouse-initrd-deadline.service" \
        "$systemdsystemunitdir/treehouse-initrd-deadline.service"
    $SYSTEMCTL -q --root "$initdir" add-wants sysinit.target treehouse-initrd-deadline.service
    # the hardware watchdog, armed by systemd from the start of the initramfs on (the real system arms it again)
    if [[ -f /etc/systemd/system.conf.d/60-sharedbox-watchdog.conf ]]; then
        inst_simple /etc/systemd/system.conf.d/60-sharedbox-watchdog.conf
    fi
    if [[ -f /etc/modules-load.d/sharedbox-watchdog.conf ]]; then
        inst_simple /etc/modules-load.d/sharedbox-watchdog.conf
        for m in $(grep -v '^#' /etc/modules-load.d/sharedbox-watchdog.conf); do
            hostonly='' instmods "$m"
        done
    fi
}
