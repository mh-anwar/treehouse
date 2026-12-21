#!/usr/bin/env bash
# Remove sharedbox's services and files. Friend accounts and their homes are KEPT
# unless --remove-users is given. Never restarts sshd or tailscaled (treehouse's sshd drop-in and PAM tweak are taken back; they apply at sshd's next start). Networking: only the Wi-Fi goes back from
# treehouse's any-dongle config to netplan's (kept as it is if that would leave the box offline).
#
#   sudo ./uninstall.sh [--remove-users]
set -euo pipefail
[[ $EUID == 0 ]] || { echo "run with sudo" >&2; exit 1; }

if [[ ${1:-} == --remove-users ]]; then
    for u in $(python3 -c 'import json;print(" ".join(json.load(open("/var/lib/sharedbox/users.json"))["users"]))' 2>/dev/null); do
        sharedbox-admin remove "$u" --archive || true
    done
fi

# remote recovery: GRUB entries, dracut modules, kernel hooks and firewall rules go first (needs the program)
/usr/lib/sharedbox/sharedbox-recovery teardown 2>/dev/null || true
# ...and the same files again without it (the program may be broken or gone); GRUB's menu is rebuilt without the
# entries, so treehouse.recovery=1 leaves the command line and copies of the deadline in startup images stay inert
th_grub=0
for f in /etc/grub.d/01_treehouse-fallback /etc/grub.d/42_treehouse-recovery /etc/default/grub.d/90-treehouse-recovery.cfg; do
    [[ -e $f ]] && { rm -f "$f"; th_grub=1; }
done
rm -f /etc/dracut.conf.d/90-treehouse-recovery.conf /usr/lib/systemd/system-generators/treehouse-safe-mode \
    /etc/kernel/postinst.d/zzz-treehouse-recovery /etc/kernel/postrm.d/zzz-treehouse-recovery
rm -rf /usr/lib/dracut/modules.d/90treehouse /usr/lib/dracut/modules.d/91treehouse-rescue /boot/treehouse
if [[ -e /boot/grub/grubenv ]] && command -v grub-editenv >/dev/null; then
    grub-editenv /boot/grub/grubenv unset th_try th_pin 2>/dev/null || true
fi
if [[ $th_grub == 1 ]] && command -v update-grub >/dev/null; then update-grub 2>/dev/null || true; fi
systemctl disable --now sharedbox-cloudflared.service sharedbox-gate.service sharedbox-web.service sharedbox-provision.path sharedbox-requests.path \
    sharedbox-janitor.timer sharedbox-tick.timer sharedbox-sweep.timer sharedbox-fed.timer sharedbox-guard.timer sharedbox-t3-naps.timer sharedbox-tools-update.timer sharedbox-autoupdate.timer sharedbox-reboot.timer sharedbox-update-reboot.timer sharedbox-backup.timer \
    sharedbox-backup-serve.service sharedbox-backup-prune.timer sharedbox-backup-check.timer \
    sharedbox-trap.service sharedbox-canary.service sharedbox-recovery-heal.timer sharedbox-recovery-watch.timer \
    sharedbox-recovery-check.path sharedbox-recovery-sshd.service sharedbox-recovery-deadline.service \
    sharedbox-recovery-boot-ok.service 2>/dev/null || true
# not stopped: stopping it runs its startup-chain check now; with its program gone it does nothing at shutdown
systemctl disable sharedbox-recovery-shutdown.service 2>/dev/null || true
# keeping other machines' backups: the units' drop-ins and rest-server itself go; the backups, their sign-ins
# (/etc/sharedbox/backup-serve) and the sbbackup account stay
rm -rf /etc/systemd/system/sharedbox-backup-serve.service.d /etc/systemd/system/sharedbox-backup-prune.service.d
if [[ -L /usr/local/bin/rest-server && $(readlink /usr/local/bin/rest-server) == /opt/sharedbox/rest-server/* ]]; then
    rm -f /usr/local/bin/rest-server
fi
rm -rf /opt/sharedbox/rest-server
# files of retired features (decoy-port trap, canary tripwire): only the canary's own unchanged decoys
python3 -I "$(dirname "$0")/lib/sbretired.py" /etc/sharedbox/sharedbox.conf /var/lib/sharedbox || true
rm -rf /var/lib/sharedbox/trap /var/lib/sharedbox/alerts
rm -f /var/lib/sharedbox/canary.jsonl /var/lib/sharedbox/canary-planted.json
# retired per-user agent version pins (`box updates manual`)
rm -rf /var/lib/sharedbox/agent-pins
# network self-recovery: the Wi-Fi goes back to netplan first. Exit 3 = kept on treehouse's any-dongle config,
# because netplan's config names another dongle and there's no cable (the box would go offline); those files stay.
# SATA ports back to full link speed (the kernel's safe choice) before and after the watcher stops, so none is left
# saving power with nothing to raise it when a disk is mounted; then treehouse's udev rule goes
sata_full_speed() {
    for p in /sys/class/scsi_host/host*/link_power_management_policy; do
        [[ -e $p ]] && { echo max_performance > "$p"; } 2>/dev/null || true
    done
}
sata_full_speed
systemctl disable --now sharedbox-netguard.timer sharedbox-wifi-guard.timer sharedbox-agent-guard.service \
    sharedbox-checkq.service sharedbox-sata-watch.service 2>/dev/null || true
sata_full_speed
rm -f /etc/udev/rules.d/65-sharedbox-sata-lpm.rules
udevadm control --reload 2>/dev/null || true
# Wi-Fi standby: with both timers off, stop a tick or check still running (SIGTERM, and stop waits for it to end), so
# none can put the Wi-Fi on standby after this. That is safe even mid-standby: the Wi-Fi comes back on right after.
systemctl stop sharedbox-netguard.service sharedbox-wifi-guard.service 2>/dev/null || true
if [[ -x /usr/lib/sharedbox/sharedbox-wifi-guard ]]; then
    /usr/lib/sharedbox/sharedbox-wifi-guard resume --why "treehouse is being removed" || true
fi
# Nothing would lift a standby after this: if a Wi-Fi radio is still switched off, try once more directly, and if it
# stays off, stop here with treehouse's Wi-Fi check running again rather than remove it and strand the machine.
wifi_blocked() {
    local d
    for d in /sys/class/rfkill/rfkill*; do
        if [[ -e $d/type && $(cat "$d/type") == wlan && $(cat "$d/soft") == 1 ]]; then return 0; fi
    done
    return 1
}
if wifi_blocked; then
    if command -v rfkill >/dev/null 2>&1; then rfkill unblock wlan 2>/dev/null || true; fi
    for d in /sys/class/rfkill/rfkill*; do
        if [[ -e $d/type && $(cat "$d/type") == wlan ]]; then echo 0 > "$d/soft" 2>/dev/null || true; fi
    done
fi
if wifi_blocked; then
    echo "WARNING: a Wi-Fi radio is still switched off and could not be switched back on." >&2
    echo "Uninstall stopped here, with treehouse's Wi-Fi check running again, so this machine isn't cut off." >&2
    echo "Fix the radio (rfkill list), then run uninstall.sh again." >&2
    systemctl enable --now sharedbox-wifi-guard.timer 2>/dev/null || true
    exit 1
fi
KEEP_WIFI=0
if [[ -x /usr/lib/sharedbox/sharedbox-netguard ]]; then
    rc=0
    systemd-run --wait --collect --quiet --unit=sharedbox-wifi-restore -p SyslogIdentifier=sharedbox-netguard \
        /usr/lib/sharedbox/sharedbox-netguard wifi-restore || rc=$?
    [[ $rc == 3 ]] && KEEP_WIFI=1
fi
if [[ $KEEP_WIFI == 1 ]]; then
    cp /etc/systemd/system/sharedbox-wifi@.service /run/sharedbox-wifi@.service.keep 2>/dev/null || true
    echo "kept: Wi-Fi on /etc/sharedbox/wifi, /etc/systemd/network/80-sharedbox-wifi.network, /etc/udev/rules.d/99-sharedbox-wifi.rules (netplan's Wi-Fi config names another dongle)"
else
    rm -f /etc/systemd/network/80-sharedbox-wifi.network /etc/udev/rules.d/99-sharedbox-wifi.rules
    udevadm control --reload 2>/dev/null || true
    networkctl reload 2>/dev/null || true
fi
# shared servers (box shared): stopped and their units removed; their code in /srv/shared is kept
for u in /etc/systemd/system/sb-shared-*.service; do
    [[ -e $u ]] && systemctl disable --now "$(basename "$u")" 2>/dev/null || true
done
rm -f /etc/systemd/system/sb-shared-*.service /etc/systemd/system/sharedbox-shared.slice
# every treehouse unit, read from what's there rather than a list kept by hand (the health timers, the Telegram bot
# and the tune service were missed that way); the Wi-Fi unit was settled above
for f in /etc/systemd/system/sharedbox-*.service /etc/systemd/system/sharedbox-*.timer /etc/systemd/system/sharedbox-*.path; do
    [[ -e $f ]] || continue
    [[ $(basename "$f") == sharedbox-wifi@.service ]] && continue
    systemctl disable --now "$(basename "$f")" 2>/dev/null || true
done
rm -f /etc/systemd/system/sharedbox-*.{service,timer,path}
rm -f /etc/systemd/system/treehouse-rescue.target /etc/systemd/system/heavy.slice /run/lock/treehouse-docker-jobs.lock
rm -rf /etc/systemd/system/sharedbox-gate.service.d
if [[ $KEEP_WIFI == 1 && -e /run/sharedbox-wifi@.service.keep ]]; then
    mv /run/sharedbox-wifi@.service.keep /etc/systemd/system/sharedbox-wifi@.service
fi
# apt timer drop-ins exist only on Debian/Ubuntu (install.sh adds nothing like it on Arch); no-ops elsewhere
rm -f /etc/systemd/system/apt-daily.timer.d/sharedbox.conf /etc/systemd/system/apt-daily-upgrade.timer.d/sharedbox.conf
rmdir /etc/systemd/system/apt-daily.timer.d /etc/systemd/system/apt-daily-upgrade.timer.d 2>/dev/null || true
# epmd local-only drop-in (install.sh, full profile's Erlang): Erlang stays installed, so its socket goes back to
# the package's own listen addresses at the next restart
rm -f /etc/systemd/system/epmd.socket.d/60-sharedbox.conf
rmdir /etc/systemd/system/epmd.socket.d 2>/dev/null || true
rm -f /etc/systemd/system/user.slice.d/60-sharedbox.conf /etc/systemd/system/user@.service.d/60-sharedbox-oomd.conf \
    /etc/systemd/oomd.conf.d/60-sharedbox.conf
rmdir /etc/systemd/system/user.slice.d /etc/systemd/system/user@.service.d /etc/systemd/oomd.conf.d 2>/dev/null || true
# the admins' own limits (friends' stay, as said below): the owner isn't left capped by a machine-wide setting
ADMINS=$(sed -n 's/^ADMIN_USERS=//p' /etc/sharedbox/sharedbox.conf 2>/dev/null | tail -1 | tr ',' ' ')
for u in $ADMINS; do
    uid=$(id -u "$u" 2>/dev/null) || continue
    rm -f "/etc/systemd/system/user-$uid.slice.d/60-sharedbox.conf"
    rmdir "/etc/systemd/system/user-$uid.slice.d" 2>/dev/null || true
done
systemctl daemon-reload
systemctl reset-failed 'sharedbox-*' 2>/dev/null || true
systemctl try-restart systemd-oomd 2>/dev/null || true
if systemctl cat apt-daily-upgrade.timer >/dev/null 2>&1; then
    systemctl restart apt-daily.timer apt-daily-upgrade.timer 2>/dev/null || true   # back to Ubuntu's schedule
fi
# box tuning: back to the kernel's defaults at the next reboot (nothing is changed on the running system)
rm -f /etc/sysctl.d/60-sharedbox-*.conf /etc/modules-load.d/sharedbox-bbr.conf /etc/apt/apt.conf.d/60-sharedbox-updates /etc/modprobe.d/60-sharedbox-wifi.conf
if [[ -e /swap.treehouse ]]; then swapoff /swap.treehouse 2>/dev/null && rm -f /swap.treehouse; fi
# treehouse's Claude Code hooks (command guard, agent balancing) point into what goes next: take them out of every
# account's settings, AS that account (never root editing someone's home); everything else in the file stays
if [[ -f /usr/lib/sharedbox/sbhooks.py ]]; then
    while IFS=: read -r name _ uid _ _ home _; do
        if (( uid >= 1000 && uid < 60000 )) && [[ -f $home/.claude/settings.json ]]; then
            runuser -u "$name" -- python3 -I /usr/lib/sharedbox/sbhooks.py remove || true
        fi
    done < <(getent passwd)
fi
# every file `sharedbox-tune apply` wrote (sshd and PAM tweaks, limits, the watchdog, udev rules, GRUB drop-ins,
# journald, earlyoom's defaults, environment files): taken back while the tool is still here
if [[ -x /usr/lib/sharedbox/sharedbox-tune ]]; then
    /usr/lib/sharedbox/sharedbox-tune revert || echo "warning: some tuning could not be taken back" >&2
fi
rm -rf /usr/lib/sharedbox /usr/share/sharedbox
rm -rf /var/cache/restic-serve /var/lib/sharedbox-backup-serve   # the keeper's cache and htpasswd (rebuilt from /etc/sharedbox)
# test/build container limit and `heavy`: only our own links go (someone's own file there stays)
for n in docker heavy; do
    [[ $(readlink "/usr/local/bin/$n" 2>/dev/null) == /usr/lib/sharedbox/* ]] && rm -f "/usr/local/bin/$n"
done
rm -f /usr/local/bin/box /usr/local/sbin/sharedbox-admin /usr/local/sbin/sharedbox-janitor /usr/local/sbin/sharedbox-tools \
    /etc/profile.d/sharedbox.sh
echo "if you turned on the public front door: sudo tailscale funnel --https=443 off   (not done here; tailscaled is never touched)"
echo "Cloudflare mode: the tunnel, DNS record and Access app stay in your Cloudflare account (delete them in the dashboard); cloudflared stays installed"
echo "removed. Kept: system packages and agents installed by sharedbox-tools, /etc/sharedbox, /var/lib/sharedbox (archives, registry), friend accounts and their limit drop-ins, shared servers' code in /srv/shared and the sbshared user."
echo "Not put back: snapd, if treehouse removed it (sudo apt install snapd brings it back), and the git defaults in /etc/gitconfig. Kernel and boot settings go back to the distro's at the next restart."
