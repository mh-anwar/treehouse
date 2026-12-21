#!/bin/bash
# Runs as root inside the builder VM (the stock Ubuntu cloud image, booted with UEFI).
# Lays out a blank disk the way a server install would, copies the running system onto it and makes it
# bootable on its own firmware.
#
#   build-target.sh uefi DISK   GPT: ESP 512M (vfat, /boot/efi) + ext4 root by UUID, /boot inside root,
#                               grub-efi-amd64-signed + shim
#   build-target.sh bios DISK   GPT: 1M bios_grub + 1G ext4 /boot + LVM PV -> ubuntu-vg/ubuntu-lv ext4 root,
#                               grub-pc
#
# The initramfs made here is generic (--no-hostonly): dracut in a chroot would record the *builder's* disks.
# finalize.sh regenerates it with Ubuntu's defaults (hostonly) on the target's first real boot.
set -euo pipefail
variant=$1 disk=$2
export DEBIAN_FRONTEND=noninteractive
log() { echo "[build-target $variant] $*"; }
[ -b "$disk" ] || { echo "no disk $disk" >&2; exit 1; }
disk=$(readlink -f "$disk")
part() { echo "${disk}$1"; }   # virtio: /dev/vdb -> /dev/vdb1
mnt=/mnt/target-$variant

# ---- packages the fleet has and the stock cloud image lacks (once per builder)
if [ ! -e /var/lib/vmlab-builder-pkgs ]; then
  log "installing packages in the builder (linux-generic, ufw, efibootmgr, ...)"
  apt-get update -q
  apt-get install -y -q --no-install-recommends linux-generic ufw efibootmgr ethtool dosfstools lvm2 rsync gdisk \
    wakeonlan >/dev/null
  touch /var/lib/vmlab-builder-pkgs
fi

# ---- partition + filesystems
log "partitioning $disk"
wipefs -aq "$disk"
if [ "$variant" = uefi ]; then
  sfdisk -q "$disk" <<EOF
label: gpt
size=512MiB, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B, name="EFI System Partition"
type=0FC63DAF-8483-4772-8E79-3D69D8477DE4
EOF
  udevadm settle
  mkfs.vfat -F 32 "$(part 1)" >/dev/null
  mkfs.ext4 -q -F "$(part 2)"
  rootdev=$(part 2)
else
  sfdisk -q "$disk" <<EOF
label: gpt
size=1MiB, type=21686148-6449-6E6F-744E-656564454649
size=1GiB, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4
type=E6D6D379-F507-44C2-A23C-238F2A3DF928
EOF
  udevadm settle
  mkfs.ext4 -q -F "$(part 2)"
  vgremove -fy ubuntu-vg >/dev/null 2>&1 || true
  pvcreate -fy "$(part 3)" >/dev/null
  vgcreate -y ubuntu-vg "$(part 3)" >/dev/null
  lvcreate -y -l 100%FREE -n ubuntu-lv ubuntu-vg >/dev/null
  mkfs.ext4 -q -F /dev/ubuntu-vg/ubuntu-lv
  rootdev=/dev/mapper/ubuntu--vg-ubuntu--lv
fi
udevadm settle

# ---- copy the running system
mkdir -p "$mnt"
mount "$rootdev" "$mnt"
if [ "$variant" = bios ]; then mkdir -p "$mnt/boot"; mount "$(part 2)" "$mnt/boot"; fi
log "copying the system"
rsync -aHAXx --numeric-ids --delete \
  --exclude=/proc/* --exclude=/sys/* --exclude=/dev/* --exclude=/run/* --exclude=/tmp/* --exclude=/mnt/* \
  --exclude=/var/lib/cloud/* --exclude=/swap.img --exclude=/var/lib/vmlab-builder-pkgs \
  --exclude=/boot/* / "$mnt/"
rsync -aHAX --numeric-ids --exclude=/efi/* --exclude=/lost+found /boot/ "$mnt/boot/"
mkdir -p "$mnt/boot/efi"
if [ "$variant" = uefi ]; then mount "$(part 1)" "$mnt/boot/efi"; fi

# ---- identity + config that must be right before the first boot
uuid() { blkid -s UUID -o value "$1"; }
if [ "$variant" = uefi ]; then
  cat > "$mnt/etc/fstab" <<EOF
# vmlab uefi layout: root ext4 by UUID with /boot inside, ESP vfat on /boot/efi
UUID=$(uuid "$rootdev") / ext4 defaults 0 1
UUID=$(uuid "$(part 1)") /boot/efi vfat umask=0077 0 1
EOF
else
  cat > "$mnt/etc/fstab" <<EOF
# vmlab bios layout: root on LVM, separate /boot ext4
/dev/disk/by-id/dm-uuid-LVM-$(lvs --noheadings -o vg_uuid,lv_uuid ubuntu-vg/ubuntu-lv | tr -d ' -') / ext4 defaults 0 1
UUID=$(uuid "$(part 2)") /boot ext4 defaults 0 2
EOF
fi
: > "$mnt/etc/machine-id"
rm -f "$mnt/var/lib/dbus/machine-id"
echo labbase > "$mnt/etc/hostname"
touch "$mnt/etc/cloud/cloud-init.disabled"
rm -f "$mnt"/etc/netplan/*.yaml
# Harness NIC (QEMU user-mode net, host -> guest SSH). Named mgmt0 so the harness-only ufw rule can name it.
cat > "$mnt/etc/netplan/01-vmlab-mgmt.yaml" <<'EOF'
# vmlab harness-only: the host's SSH path into the VM (QEMU user-mode NIC). Not part of the fleet setup.
network:
  version: 2
  renderer: networkd
  ethernets:
    mgmt0:
      match:
        macaddress: "52:54:00:00:00:01"
      set-name: mgmt0
      dhcp4: true
      dhcp6: false
EOF
chmod 600 "$mnt/etc/netplan/01-vmlab-mgmt.yaml"
rm -f "$mnt/etc/default/grub.d/50-cloudimg-settings.cfg"
cat > "$mnt/etc/default/grub.d/50-vmlab.cfg" <<'EOF'
# vmlab: Ubuntu server defaults (hidden menu, timeout 0, recordfail as shipped) plus a serial console so the
# harness can read GRUB, the kernel and systemd on ttyS0. Serial output is the only lab-only difference here.
GRUB_TIMEOUT_STYLE=hidden
GRUB_TIMEOUT=0
GRUB_CMDLINE_LINUX_DEFAULT=""
GRUB_CMDLINE_LINUX="console=tty0 console=ttyS0,115200n8"
GRUB_TERMINAL="serial console"
GRUB_SERIAL_COMMAND="serial --unit=0 --speed=115200"
EOF

# ---- chroot: bootloader + generic initramfs
for m in dev dev/pts proc sys run; do mount --bind "/$m" "$mnt/$m"; done
trap 'for m in run sys proc dev/pts dev; do umount -l "$mnt/$m" 2>/dev/null || true; done' EXIT
in_chroot() { chroot "$mnt" /usr/bin/env DEBIAN_FRONTEND=noninteractive "$@"; }
# purging the other GRUB flavour deletes /etc/default/grub (ucf-managed); keep the system's copy
cp -a "$mnt/etc/default/grub" /tmp/vmlab-default-grub
if [ "$variant" = uefi ]; then
  echo "grub-efi-amd64 grub2/update_nvram boolean false" | in_chroot debconf-set-selections
  log "UEFI bootloader: grub-efi-amd64 (removes grub-pc), shim"
  in_chroot apt-get install -y -q grub-efi-amd64 grub-efi-amd64-signed shim-signed >/dev/null
  in_chroot apt-get purge -y -q grub-pc grub-pc-bin >/dev/null 2>&1 || true
  in_chroot grub-install --target=x86_64-efi --efi-directory=/boot/efi --bootloader-id=ubuntu \
    --uefi-secure-boot --no-nvram
  # also the removable path (EFI/BOOT/BOOTX64.EFI) so firmware with empty NVRAM finds it on the first boot
  in_chroot grub-install --target=x86_64-efi --efi-directory=/boot/efi --uefi-secure-boot --removable
else
  echo "grub-pc grub-pc/install_devices multiselect /dev/disk/by-id/virtio-vmlab-root" | in_chroot debconf-set-selections
  log "BIOS bootloader: grub-pc (removes grub-efi/shim)"
  in_chroot apt-get purge -y -q grub-efi-amd64-signed shim-signed grub-efi-amd64-bin grub-efi-amd64 >/dev/null 2>&1 || true
  in_chroot apt-get install -y -q grub-pc >/dev/null 2>&1 || true
  in_chroot grub-install --target=i386-pc "$disk"
fi
[ -f "$mnt/etc/default/grub" ] || cp -a /tmp/vmlab-default-grub "$mnt/etc/default/grub"
log "generic initramfs for the first boot"
in_chroot dracut --no-hostonly --force --regenerate-all
in_chroot update-grub 2>&1 | tail -2
in_chroot apt-get clean
sync
for m in run sys proc dev/pts dev; do umount -l "$mnt/$m"; done
trap - EXIT
umount -R "$mnt"
[ "$variant" = bios ] && vgchange -an ubuntu-vg >/dev/null
log "done"
lsblk -o NAME,SIZE,TYPE,FSTYPE,UUID "$disk"
