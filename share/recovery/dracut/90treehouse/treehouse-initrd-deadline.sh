#!/bin/sh
# treehouse: restart a startup that hangs in the initramfs, so GRUB moves on to the next fallback entry.
# The limit counts from power-on; it waits longer while fsck runs (a big disk can take a while) and, in the
# rescue stage (treehouse.stage=5), while anyone is logged in over SSH. treehouse.deadline=0 turns it off.
# Acts only with treehouse.recovery=1 on the kernel command line: an image built before remote recovery was turned
# off (or treehouse removed) keeps this script, inert.

arg() {  # the value of NAME= on the kernel command line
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

[ "$(arg treehouse.recovery)" = 1 ] || exit 0
stage=$(arg treehouse.stage) || stage=1
limit=600
[ "$stage" = 5 ] && limit=3600
v=$(arg treehouse.deadline) && limit=$v
[ "$limit" = 0 ] && exit 0

extra=0
while :; do
    sleep 10
    up=$(uptime_s)
    # fsck may run long on a big disk; at most 2 h more (a stuck one must not hold the machine forever)
    if [ "$extra" -lt 7200 ] && running fsck e2fsck fsck.ext4 fsck.ext3 fsck.ext2 fsck.xfs xfs_repair fsck.btrfs \
            fsck.vfat fsck.fat; then
        extra=$((extra + 10))
        continue
    fi
    # stage 5: while someone is logged in (a live session's process, not a leftover file), up to 12 h more
    if [ "$stage" = 5 ] && [ "$extra" -lt 43200 ]; then
        live=0
        for s in /run/treehouse-rescue-sessions/*; do
            [ -e "$s" ] || continue
            if [ -d "/proc/${s##*/}" ]; then live=1; else rm -f "$s"; fi
        done
        if [ "$live" = 1 ]; then extra=$((extra + 10)); continue; fi
    fi
    [ "$up" -ge $((limit + extra)) ] && break
done

msg="treehouse: startup has been stuck in the initramfs for $((limit + extra)) s; restarting so the next boot uses the next fallback entry"
echo "<2>$msg" > /dev/kmsg 2>/dev/null
for c in /dev/console /dev/ttyS0 /dev/tty1; do echo "$msg" > "$c" 2>/dev/null; done
sync
systemctl --no-block --force reboot 2>/dev/null
sleep 30
echo s > /proc/sysrq-trigger 2>/dev/null
sleep 2
echo b > /proc/sysrq-trigger
