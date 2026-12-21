#!/usr/bin/env bash
# A UEFI VM to rehearse treehouse-convert (a Debian/Ubuntu image) or treehouse-setup (nix build
# .#test-fresh-image) on (docs/nixos.md sections 2 and 7): q35 (the Intel TCO
# watchdog real machines have, resetting the VM), OVMF with writable firmware variables (BootNext, BootOrder),
# a virtio disk, user networking with SSH forwarded. Runs on the host, not in a Nix build.
#
#   uefi-vm.sh up BASE.qcow2 BASE-VARS.fd SSH-KEY [SSH-USER]   overlay of BASE (BASE untouched), disk grown to
#                                                                 60 GB, started in the background
#   uefi-vm.sh ssh [-p PORT] CMD...      run CMD in the VM (port P = its sshd, P+1 = early-boot SSH)
#   uefi-vm.sh wait [PORT] [SECS]        wait until SSH answers on PORT
#   uefi-vm.sh boot-id                   the VM's boot id (or nothing)
#   uefi-vm.sh mon CMD                   QEMU monitor command (system_reset, info status, ...)
#   uefi-vm.sh down                      stop the VM (the overlay stays; rm -rf $W to start over)
set -euo pipefail
W=${W:-$HOME/th-convert}          # one folder per VM
P=${P:-2240}                       # SSH on P, early-boot SSH on P+1
cmd=${1:?up|ssh|wait|boot-id|mon|down}; shift || true
cfg() { cat "$W/$1"; }
case $cmd in
up)
  base=${1:?base qcow2}; vars=${2:?base vars}; key=${3:?ssh key}; user=${4:-lab}
  mkdir -p "$W"
  if [ ! -f "$W/disk.qcow2" ]; then
    qemu-img create -q -f qcow2 -F qcow2 -b "$(readlink -f "$base")" "$W/disk.qcow2" 60G
    cp "$vars" "$W/vars.fd"; chmod u+w "$W/vars.fd"
  fi
  cp "$key" "$W/key"; chmod 600 "$W/key"; echo "$user" > "$W/user"
  code=/usr/share/OVMF/OVMF_CODE_4M.fd
  qemu-system-x86_64 -name "th-$(basename "$W")" -daemonize -pidfile "$W/qemu.pid" \
    -machine q35,accel=kvm -global ICH9-LPC.noreboot=false -cpu host -smp 4 -m 6144 \
    -drive if=pflash,format=raw,readonly=on,file=$code \
    -drive if=pflash,format=raw,file="$W/vars.fd" \
    -drive file="$W/disk.qcow2",if=none,id=d0,format=qcow2,cache=unsafe \
    -device virtio-blk-pci,drive=d0,serial=thconvert01 \
    -netdev user,id=n0,hostfwd=tcp:127.0.0.1:$P-:22,hostfwd=tcp:127.0.0.1:$((P + 1))-:2222 \
    -device virtio-net-pci,netdev=n0,mac=52:54:00:00:00:01,romfile= \
    -chardev file,id=s0,path="$W/serial.log",append=on -serial chardev:s0 \
    -monitor unix:"$W/mon.sock",server,nowait -display none
  echo "started (serial: $W/serial.log)"
  ;;
ssh)
  port=$P; if [ "${1:-}" = -p ]; then port=$2; shift 2; fi
  user=$(cfg user); [ "$port" = $((P + 1)) ] && user=root
  exec ssh -p "$port" -i "$W/key" -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null \
    -o LogLevel=ERROR -o ConnectTimeout=5 -o BatchMode=yes -o ServerAliveInterval=5 -o ServerAliveCountMax=4 \
    "$user@127.0.0.1" "$@"
  ;;
wait)
  port=${1:-$P}; secs=${2:-600}; t0=$(date +%s)
  while :; do
    if ssh-keyscan -T 3 -p "$port" 127.0.0.1 2>/dev/null | grep -q ssh-; then
      echo "port $port answers after $(( $(date +%s) - t0 )) s"; exit 0; fi
    [ $(( $(date +%s) - t0 )) -ge "$secs" ] && { echo "port $port silent for $secs s"; exit 1; }
    sleep 2
  done
  ;;
boot-id) "$0" ssh cat /proc/sys/kernel/random/boot_id 2>/dev/null || true ;;
mon) echo "$*" | socat - UNIX-CONNECT:"$W/mon.sock" ;;
down) [ -f "$W/qemu.pid" ] && kill "$(cat "$W/qemu.pid")" 2>/dev/null; rm -f "$W/qemu.pid"; echo stopped ;;
esac
