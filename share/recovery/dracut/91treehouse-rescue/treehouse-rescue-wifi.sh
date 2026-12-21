#!/bin/sh
# Start wpa_supplicant on every Wi-Fi interface (they may show up late: USB dongles), then wait.
command -v rfkill > /dev/null && rfkill unblock wifi 2> /dev/null
while :; do
    for i in /sys/class/net/*; do
        n=$(basename "$i")
        [ -d "$i/wireless" ] || [ -d "$i/phy80211" ] || continue
        [ -e "/run/treehouse-wpa-$n.pid" ] && kill -0 "$(cat "/run/treehouse-wpa-$n.pid")" 2> /dev/null && continue
        ip link set "$n" up 2> /dev/null
        wpa_supplicant -B -i "$n" -c /etc/treehouse/wpa_supplicant.conf -P "/run/treehouse-wpa-$n.pid"
    done
    sleep 15
done
