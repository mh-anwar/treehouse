#!/bin/sh
# treehouse: restart a startup that never gets the machine reachable, so GRUB moves on to the next fallback entry.
# The startup counts as good once the essentials are up (the SSH server, the network step of startup, Tailscale:
# each only where it's enabled), or once everything finished (`running`/`degraded`), whichever comes first: a slow
# unit, snap seeding or a long rebuild never restarts a machine that can be reached. 20 minutes from power-on; 3 once
# it sits in emergency mode (nobody can type there: the machine has no keyboard user). Waits longer while fsck or a
# package install runs. Acts only with treehouse.recovery=1 on the kernel command line (remote recovery's boot parts
# on); treehouse.deadline=0 turns it off.
# In rescue mode (treehouse.stage=4: treehouse-rescue.target doesn't pull in timers.target, so the scheduled restart
# never runs there) it then tries a normal startup again after
# a few hours (treehouse.rescue_return, seconds), never while someone is logged in.
arg() {
    read -r cl < /proc/cmdline
    for w in $cl; do
        case "$w" in "$1"=*) echo "${w#*=}"; return 0 ;; esac
    done
    return 1
}
running() {  # a process of root's whose name is one of the arguments (an account can name a process "fsck")
    for c in /proc/[0-9]*/comm; do
        read -r n < "$c" 2>/dev/null || continue
        for want in "$@"; do
            if [ "$n" = "$want" ]; then
                while read -r k v _; do
                    [ "$k" = "Uid:" ] && { [ "$v" = 0 ] && return 0; break; }
                done < "${c%/comm}/status"
            fi
        done
    done
    return 1
}
uptime_s() {  # whole seconds since power-on, with shell built-ins only (no cut in the initramfs)
    read -r u _ < /proc/uptime
    echo "${u%%.*}"
}
up_if_enabled() {  # one of these units is active, or none of them is enabled (then it doesn't count)
    for u in "$@"; do
        systemctl -q is-active "$u" 2> /dev/null && return 0
    done
    for u in "$@"; do
        [ "$(systemctl is-enabled "$u" 2> /dev/null)" = enabled ] && return 1
    done
    return 0
}
essentials_up() {
    up_if_enabled ssh.socket ssh.service sshd.service || return 1
    up_if_enabled tailscaled.service || return 1
    # the network step of startup is done (no job left for it; the network may still be down: a router that's off
    # must never send the machine into its fallback entries)
    [ -z "$(systemctl show -p Job --value network-online.target 2> /dev/null)" ] || return 1
    return 0
}
boot_good() {
    case "$(systemctl is-system-running 2> /dev/null)" in running|degraded) return 0 ;; esac
    essentials_up
}
tailscale_ssh() {  # a Tailscale SSH session: tailscaled starts each one as a child of itself (`tailscaled be-child ssh`)
    for c in /proc/[0-9]*/comm; do
        read -r n < "$c" 2> /dev/null || continue
        [ "$n" = tailscaled ] || continue
        pp=""
        while read -r k v _; do
            [ "$k" = "PPid:" ] && { pp=$v; break; }
        done < "${c%/comm}/status"
        [ -n "$pp" ] && read -r pn < "/proc/$pp/comm" 2> /dev/null && [ "$pn" = tailscaled ] && return 0
    done
    return 1
}
user_session() {  # a logind session of a person (Class user, user-early for root, user-light...): every lingering
    # account also has a "manager" one, which is nobody
    for s in $(loginctl list-sessions --no-legend 2> /dev/null | while read -r id _; do echo "$id"; done); do
        case "$(loginctl show-session "$s" -p Class --value 2> /dev/null)" in user*) return 0 ;; esac
    done
    return 1
}
logged_in() {  # recovery or normal SSH (sshd-session), Tailscale SSH, a console login, a person's logind session
    running sshd-session login && return 0
    tailscale_ssh && return 0
    [ -n "$(who 2> /dev/null)" ] && return 0
    user_session && return 0
    return 1
}
clear_count() {
    [ -e /boot/grub/grubenv ] && grub-editenv /boot/grub/grubenv unset th_try 2> /dev/null
    return 0
}
restart() {
    echo "<2>$1" > /dev/kmsg 2> /dev/null
    for c in /dev/console /dev/ttyS0 /dev/tty1; do echo "$1" > "$c" 2> /dev/null; done
    logger -t sharedbox-recovery -p user.crit "$1" 2> /dev/null
    sync
    systemctl --no-block --force reboot
    sleep 60
    echo s > /proc/sysrq-trigger
    sleep 2
    echo b > /proc/sysrq-trigger
}

[ "$(arg treehouse.recovery)" = 1 ] || exit 0
limit=1200
v=$(arg treehouse.deadline) && limit=$v
[ "$limit" = 0 ] && exit 0
stage=$(arg treehouse.stage) || stage=1
extra=0
emerg=0
good=0
while :; do
    [ -e /run/treehouse-boot-ok ] && break
    sleep 10
    # good even if sharedbox-recovery boot-ok (Python) can't run; GRUB's count is cleared here too, so a broken
    # Python never sends the next restart into safe mode
    if boot_good; then
        good=1
        break
    fi
    # fsck or a package install may run long at startup; at most 2 h more (a process can take one of these names)
    if [ "$extra" -lt 7200 ] && running fsck e2fsck fsck.ext4 xfs_repair fsck.btrfs dpkg apt-get unattended-upgr; then
        extra=$((extra + 10))
        continue
    fi
    if systemctl -q is-active emergency.target 2> /dev/null || systemctl -q is-active rescue.target 2> /dev/null; then
        emerg=$((emerg + 10))
        [ "$emerg" -ge 180 ] && restart "treehouse: startup stopped in emergency mode; restarting so the next boot uses the next fallback entry"
    fi
    up=$(uptime_s)
    [ "$up" -ge $((limit + extra)) ] && restart "treehouse: startup didn't get the machine reachable; restarting so the next boot uses the next fallback entry"
done
[ "$good" = 1 ] && clear_count

[ "$stage" = 4 ] || exit 0
# rescue mode: back to a normal startup after a while (the count is cleared, so GRUB starts the normal entry; if that
# fails again, the fallback entries come round again: one try every few hours, not a loop)
back=21600
v=$(arg treehouse.rescue_return) && back=$v
[ "$back" = 0 ] && exit 0
while :; do
    sleep 300
    [ "$(uptime_s)" -ge "$back" ] || continue
    # someone is logged in: not now
    logged_in && continue
    [ -e /run/treehouse-rescue-hold ] && continue
    clear_count
    restart "treehouse: rescue mode for $((back / 3600)) h; restarting to try a normal startup again"
done
