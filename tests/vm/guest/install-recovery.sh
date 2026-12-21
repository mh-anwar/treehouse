#!/bin/sh
# vmlab: install treehouse's remote-recovery component into this VM from a checkout pushed to $1 (default
# /opt/sharedbox), the way install.sh lays it out, without the rest of treehouse. Then `setup` and `heal` (which
# rebuilds the startup images with the deadline and builds the generic ones). Run as root. Idempotent.
set -e
src=${1:-/opt/sharedbox}
boxes=${2:-}
install -d -m 755 /usr/lib/sharedbox /usr/share/sharedbox /etc/sharedbox /var/lib/sharedbox
for f in "$src"/lib/sb*.py; do install -m 644 "$f" /usr/lib/sharedbox/; done
install -m 755 "$src/lib/sharedbox-recovery" /usr/lib/sharedbox/sharedbox-recovery
rm -rf /usr/share/sharedbox/recovery
cp -r "$src/share/recovery" /usr/share/sharedbox/recovery
chmod -R u=rwX,go=rX /usr/share/sharedbox/recovery
install -m 644 "$src/docs/recovery.md" /usr/share/sharedbox/recovery.md
for u in "$src"/systemd/sharedbox-recovery-* "$src/systemd/treehouse-rescue.target"; do
    install -m 644 "$u" /etc/systemd/system/
done
# the kernel's panic/lockup settings every treehouse machine has (install.sh installs etc/sysctl-*.conf)
install -m 644 "$src/etc/sysctl-nofreeze.conf" /etc/sysctl.d/60-sharedbox-nofreeze.conf
sysctl -q -p /etc/sysctl.d/60-sharedbox-nofreeze.conf || true
# the watchdog the fleet has (sharedbox-tune writes this file; the lab's own setting stays too)
install -d /etc/systemd/system.conf.d
[ -e /etc/systemd/system.conf.d/60-sharedbox-watchdog.conf ] || \
    printf '[Manager]\nRuntimeWatchdogSec=60s\nRebootWatchdogSec=5min\n' > /etc/systemd/system.conf.d/60-sharedbox-watchdog.conf
conf=/etc/sharedbox/sharedbox.conf
touch "$conf"
for kv in "RECOVERY=on" "RECOVERY_SSH=on" "RECOVERY_ALERT_MIN=2" "NET_GUARD_RESTORE_MIN=1" \
          "RECOVERY_LKG_AFTER_MIN=0" ${boxes:+"BOXES=$boxes"}; do
    k=${kv%%=*}
    grep -v "^$k=" "$conf" > "$conf.new" || true
    echo "$kv" >> "$conf.new"
    mv "$conf.new" "$conf"
done
systemctl daemon-reload
/usr/lib/sharedbox/sharedbox-recovery setup
/usr/lib/sharedbox/sharedbox-recovery heal
