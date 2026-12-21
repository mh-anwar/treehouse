"""Failure injectors for vmlab. Each one is a shell script run as root inside the guest over the harness
SSH path, is idempotent (a marker in /var/lib/vmlab/faults/ makes a second run a no-op) and prints what it
changed, so the evidence ends up in the scenario result.

    inject(vm, fault, **params) -> {"fault", "params", "output", "reboot", "injected_at", "boot_before"}

`reboot` in the Fault says what has to happen for the fault to bite: "soft" = a normal `systemctl reboot`
(scheduled 3 s after the script returns, from inside the guest, so it works even when the fault cuts off
new SSH connections), "none" = the fault acts at runtime by itself (panic, hang). Any fault can be given
reboot="hard" instead (`vmlab.py inject NAME FAULT reboot=hard`): sync, then sysrq b 3 s later, so nothing that
runs at a clean shutdown (shutdown hooks, unit stops) gets a chance.
"""

import shlex
import time
from dataclasses import dataclass, field

import vmlab

COMMON = r"""
set -euo pipefail
mkdir -p /var/lib/vmlab/faults
marker=/var/lib/vmlab/faults/$FAULT
if [ -e "$marker" ]; then echo "already injected: $(cat "$marker")"; exit 0; fi
say() { echo "vmlab-fault[$FAULT]: $*"; }
kver=$(uname -r)
boot_is_mount() { mountpoint -q /boot; }
"""

REBOOT_SOFT = r"""
say "rebooting in 3s (systemctl reboot)"
systemd-run --quiet --on-active=3 --unit=vmlab-fault-reboot systemctl reboot
"""

# No clean shutdown: no shutdown units, no shutdown hooks, filesystems not unmounted. The explicit sync first makes
# sure the fault itself is on disk (like a power cut a while after the change).
REBOOT_HARD = r"""
sync
echo 1 > /proc/sys/kernel/sysrq
say "hard reboot in 3s (sync, then sysrq b: no clean shutdown)"
systemd-run --quiet --on-active=3 --unit=vmlab-fault-reboot sh -c 'echo b > /proc/sysrq-trigger'
"""


@dataclass
class Fault:
    name: str
    doc: str
    script: str
    reboot: str = "soft"          # soft | none
    params: dict = field(default_factory=dict)


FAULTS = {}


def fault(name, reboot="soft", **params):
    def deco(fn):
        FAULTS[name] = Fault(name=name, doc=(fn.__doc__ or "").strip(), script=fn(), reboot=reboot, params=params)
        return fn
    return deco


@fault("stale_initramfs_device_wait", target="auto")
def _stale_initramfs():
    """Stale hostonly initramfs waits forever for a partition whose UUID changed (the real incident).

    UEFI (target=esp, the default there): regenerate the initramfs with dracut while the ESP exists (dracut
    hostonly records a "devexists" wait for every /boot, /boot/efi... device in fstab), then reformat the ESP
    with a new volume id, copy its files back (so the firmware/shim/GRUB still boot), point fstab at the new
    UUID, and do NOT regenerate the initramfs. BIOS (target=boot): same with the separate /boot ext4
    partition (`tune2fs -U random`), plus `grub-install` + `update-grub` since GRUB's core image finds /boot by
    UUID (that is what anyone moving /boot would also run; update-grub does not rebuild the initramfs).
    Baseline: the initrd waits for the old UUID with no timeout, i.e. forever / dracut emergency shell.
    """
    return r"""
target=${target:-auto}
if [ "$target" = auto ]; then
  if mountpoint -q /boot/efi; then target=esp; elif boot_is_mount; then target=boot; else
    echo "no /boot/efi or separate /boot to break" >&2; exit 2; fi
fi
case $target in esp) mp=/boot/efi ;; boot) mp=/boot ;; *) echo "target must be esp|boot" >&2; exit 2 ;; esac
dev=$(findmnt -no SOURCE "$mp"); old=$(blkid -s UUID -o value "$dev"); fstype=$(blkid -s TYPE -o value "$dev")
say "target $mp on $dev ($fstype) UUID=$old"
grep -q "UUID=$old" /etc/fstab || { echo "fstab does not mount $mp by UUID=$old" >&2; cat /etc/fstab; exit 2; }
say "1) regenerating the initramfs now, while the device still exists (dracut defaults)"
dracut -f "/boot/initrd.img-$kver" "$kver" 2>&1 | tail -3
say "initramfs device waits:"
lsinitrd "/boot/initrd.img-$kver" | grep -o 'devexists[^ ]*' | sort -u || true
tmp=$(mktemp -d /root/vmlab-stale.XXXX)
cp -a "$mp/." "$tmp/"
umount "$mp"
say "2) reformatting / re-id'ing $dev"
if [ "$fstype" = vfat ]; then
  label=$(blkid -s LABEL -o value "$dev" || true)
  newid=$(od -An -N4 -tx4 /dev/urandom | tr -d ' \n' | tr a-f A-F)
  mkfs.vfat -F 32 ${label:+-n "$label"} -i "$newid" "$dev" >/dev/null
  mount "$dev" "$mp"; cp -r --preserve=timestamps "$tmp/." "$mp/"
else
  e2fsck -fy "$dev" >/dev/null || true
  tune2fs -U random "$dev" >/dev/null
  mount "$dev" "$mp"
fi
new=$(blkid -s UUID -o value "$dev")
sed -i "s/UUID=$old/UUID=$new/" /etc/fstab
systemctl daemon-reload
if [ "$target" = boot ]; then
  disk=/dev/$(lsblk -no PKNAME "$dev")
  grub-install --target=i386-pc "$disk" 2>&1 | tail -1
  update-grub 2>&1 | tail -1
fi
say "3) fstab now says UUID=$new; initramfs NOT regenerated, it still waits for UUID=$old"
grep "$mp" /etc/fstab
rm -rf "$tmp"
echo "$mp $old -> $new" > "$marker"
"""


@fault("broken_fstab")
def _broken_fstab():
    """A non-nofail fstab line for a filesystem that does not exist -> emergency mode after the 90 s device timeout."""
    return r"""
uuid=0badf00d-0bad-4bad-8bad-0badf00d0001
mkdir -p /srv/vmlab-missing
echo "UUID=$uuid /srv/vmlab-missing ext4 defaults 0 2   # vmlab broken_fstab" >> /etc/fstab
systemctl daemon-reload
say "added: $(tail -1 /etc/fstab)"
echo "$uuid" > "$marker"
"""


@fault("broken_netplan", mode="yaml")
def _broken_netplan():
    """Network config that leaves the box without network after boot.

    mode=yaml (default): an extra netplan file with invalid YAML, so netplan's boot-time generator writes
    nothing and systemd-networkd has no config for any NIC. mode=iface: the netplan files keep parsing but
    every `macaddress:` match points at a MAC no NIC has (the classic "wrong interface after a hardware move").
    Live network is untouched until the reboot.
    """
    return r"""
mode=${mode:-yaml}
if [ "$mode" = yaml ]; then
  printf 'network:\n  version: 2\n  ethernets: [this is: not valid yaml\n' > /etc/netplan/99-vmlab-broken.yaml
  chmod 600 /etc/netplan/99-vmlab-broken.yaml
  netplan generate 2>&1 | head -3 || true
else
  for f in /etc/netplan/*.yaml; do sed -i -E 's/(macaddress: *"?)[0-9a-fA-F:]{17}/\1de:ad:be:ef:00:01/' "$f"; done
  grep -h macaddress /etc/netplan/*.yaml
fi
say "netplan broken (mode=$mode); takes effect at the next boot"
echo "$mode" > "$marker"
"""


@fault("sshd_down", mode="config")
def _sshd_down():
    """sshd cannot start: mode=config (default) adds a config syntax error (sshd -t fails, so ssh.service fails
    on every socket activation); mode=disabled disables + masks ssh.socket and ssh.service."""
    return r"""
mode=${mode:-config}
if [ "$mode" = config ]; then
  echo "VmlabBogusOption yes" > /etc/ssh/sshd_config.d/99-vmlab-broken.conf
  sshd -t 2>&1 | head -2 || true
else
  systemctl disable ssh.socket ssh.service 2>&1 | tail -2 || true
  systemctl mask ssh.socket ssh.service 2>&1 | tail -2 || true
fi
say "sshd broken (mode=$mode); takes effect at the next boot"
echo "$mode" > "$marker"
"""


@fault("firewall_lockout")
def _firewall_lockout():
    """ufw left with default deny incoming and no allow rules at all (not even tailscale0 or the harness path).
    Acts immediately for new connections (the injecting SSH session survives as ESTABLISHED); also after reboot."""
    return r"""
ufw --force reset >/dev/null
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw --force enable >/dev/null
ufw status verbose
rm -f /etc/ufw/*.rules.[0-9]* 2>/dev/null || true
echo locked > "$marker"
"""


@fault("kernel_panic_at_boot", args="none")
def _kernel_panic_at_boot():
    """A new first GRUB entry (so it is the default) boots the current kernel with a root= that does not exist and
    no initramfs -> "VFS: Unable to mount root fs" kernel panic on every boot. Ubuntu kernels default to
    kernel.panic=0, so the box sits at the panic forever (the watchdog is not armed yet at that point).
    args=none (default): a hand-written entry with no other kernel options. args=grub: the entry also gets the
    options update-grub gives every entry (GRUB_CMDLINE_LINUX from /etc/default/grub and grub.d/*.cfg), like a
    broken kernel or root= that update-grub itself wrote."""
    return r"""
extra=""
if [ "${args:-none}" = grub ]; then
    extra=$(sh -c '. /etc/default/grub; for f in /etc/default/grub.d/*.cfg; do [ -r "$f" ] && . "$f"; done; echo "$GRUB_CMDLINE_LINUX"')
fi
if boot_is_mount; then kpath=/vmlinuz-$kver; else kpath=/boot/vmlinuz-$kver; fi
bootuuid=$(grub-probe --target=fs_uuid /boot)
cat > /etc/grub.d/07_vmlab_panic <<EOF
#!/bin/sh
cat <<'MENU'
menuentry 'vmlab: broken root= (kernel panic)' --id vmlab-panic {
	search --no-floppy --fs-uuid --set=root $bootuuid
	echo 'vmlab: booting the broken entry'
	linux $kpath root=/dev/vmlab-nonexistent ro console=tty0 console=ttyS0,115200n8 $extra
}
MENU
EOF
chmod +x /etc/grub.d/07_vmlab_panic
update-grub 2>&1 | tail -2
grep -E "^\s*(menuentry|submenu)" /boot/grub/grub.cfg | head -3 | cut -c1-100
echo "$kpath" > "$marker"
"""


@fault("kernel_panic_runtime", reboot="none")
def _kernel_panic_runtime():
    """Runtime kernel panic via sysrq-trigger c (1 s after the script returns). kernel.panic=0 means the kernel
    never reboots by itself; only the hardware watchdog armed by systemd (RuntimeWatchdogSec) can reset it."""
    return r"""
echo 1 > /proc/sys/kernel/sysrq
say "panicking in 1s"
systemd-run --quiet --on-active=1 --unit=vmlab-fault-panic sh -c 'echo c > /proc/sysrq-trigger'
date +%s > "$marker"
"""


@fault("hang", reboot="none")
def _hang():
    """Runtime livelock: SCHED_FIFO 99 busy loops pinned to every CPU, with RT throttling off
    (sched_rt_runtime_us=-1) and the fair-class deadline server's runtime set to 0, so PID 1 (and sshd, getty,
    everything non-RT) never runs again. systemd stops pinging the hardware watchdog; without a watchdog the box
    stays hung forever. (SIGSTOP of PID 1 is impossible from userspace; QMP 'stop' would also freeze the
    emulated watchdog, so it is not a realistic hang.)"""
    return r"""
echo -1 > /proc/sys/kernel/sched_rt_runtime_us
mountpoint -q /sys/kernel/debug || mount -t debugfs none /sys/kernel/debug
for f in /sys/kernel/debug/sched/fair_server/cpu*/runtime; do [ -e "$f" ] && echo 0 > "$f" 2>/dev/null || true; done
cat > /run/vmlab-hang.sh <<'EOF'
#!/bin/sh
sleep 2
n=$(nproc)
i=0
while [ $i -lt $n ]; do
  taskset -c $i chrt -f 99 sh -c 'while :; do :; done' &
  i=$((i+1))
done
wait
EOF
chmod +x /run/vmlab-hang.sh
systemd-run --quiet --unit=vmlab-fault-hang /run/vmlab-hang.sh
say "hanging all $(nproc) CPUs in 2s"
date +%s > "$marker"
"""


@fault("disk_full")
def _disk_full():
    """Root filesystem filled to 100% (including root's reserved blocks) with one big file, then reboot."""
    # The marker lives on the root filesystem too: written first, since nothing can be written once it is full
    # (the reboot is scheduled through systemd-run, which needs no space on /).
    return r"""
echo full > "$marker"
avail=$(df --output=avail -B1 / | tail -1)
fallocate -l "$avail" /var/vmlab-fill || true
dd if=/dev/zero of=/var/vmlab-fill2 bs=1M status=none 2>/dev/null || true
sync
df -h / || true
"""


@fault("bad_kernel", mode="initrd")
def _bad_kernel():
    """A newer, broken kernel becomes GRUB's default while the previous one still works.

    Installs version <cur>-999 (sorts newest, so update-grub makes it the top "Ubuntu" entry and puts the working
    kernel under "Advanced options"). mode=initrd (default): a copy of the working vmlinuz with a truncated
    initramfs (cut to 1/3) -> initramfs unpack error, then the kernel cannot mount root -> panic.
    mode=vmlinuz: a truncated vmlinuz -> GRUB fails to load it.
    """
    return r"""
mode=${mode:-initrd}
bad=$(echo "$kver" | sed -E 's/-[0-9]+-/-999-/')
[ "$bad" != "$kver" ] || bad="$kver-vmlabbad"
cp /boot/config-$kver /boot/config-$bad 2>/dev/null || true
cp /boot/System.map-$kver /boot/System.map-$bad 2>/dev/null || true
if [ "$mode" = initrd ]; then
  cp /boot/vmlinuz-$kver /boot/vmlinuz-$bad
  size=$(stat -c %s /boot/initrd.img-$kver)
  head -c $((size / 3)) /boot/initrd.img-$kver > /boot/initrd.img-$bad
else
  size=$(stat -c %s /boot/vmlinuz-$kver)
  head -c $((size / 3)) /boot/vmlinuz-$kver > /boot/vmlinuz-$bad
  cp /boot/initrd.img-$kver /boot/initrd.img-$bad
fi
update-grub 2>&1 | tail -3
grep -E "^\s*(menuentry|submenu)|^\s*linux\s" /boot/grub/grub.cfg | head -6 | cut -c1-110
ls -la /boot | grep -E "999|vmlabbad"
echo "$bad $mode" > "$marker"
"""


@fault("full_hang_initrd")
def _full_hang_initrd():
    """An initramfs that never finishes: a dracut module whose pre-mount hook sleeps forever, built into the current
    kernel's initramfs only (not persisted in dracut.conf.d, so a later `dracut --regenerate-all` repairs it)."""
    return r"""
moddir=/usr/lib/dracut/modules.d/99vmlabhang
mkdir -p "$moddir"
cat > "$moddir/module-setup.sh" <<'EOF'
#!/bin/bash
check() { return 255; }
depends() { return 0; }
install() { inst_hook pre-mount 99 "$moddir/vmlab-hang.sh"; }
EOF
cat > "$moddir/vmlab-hang.sh" <<'EOF'
#!/bin/sh
echo "vmlab: initrd hang injected, sleeping forever" > /dev/kmsg
while :; do sleep 3600; done
EOF
chmod +x "$moddir"/*.sh
dracut -f --add vmlabhang "/boot/initrd.img-$kver" "$kver" 2>&1 | tail -2
lsinitrd "/boot/initrd.img-$kver" | grep -i vmlab-hang || { echo "hook missing from initrd" >&2; exit 1; }
echo "$kver" > "$marker"
"""


def inject(vm, name, reboot=None, **params):
    if name not in FAULTS:
        raise SystemExit(f"unknown fault {name}; known: {', '.join(FAULTS)}")
    f = FAULTS[name]
    p = dict(f.params)
    p.update(params)
    reboot = reboot or f.reboot
    env = " ".join(f"{k}={shlex.quote(str(v))}" for k, v in p.items())
    script = f"FAULT={shlex.quote(name)}\n{env and 'export ' + env}\n" + COMMON + f.script
    if reboot == "soft":
        script += REBOOT_SOFT
    elif reboot == "hard":
        script += REBOOT_HARD
    elif reboot != "none":
        raise SystemExit(f"reboot must be soft, hard or none, not {reboot!r}")
    boot_before = vmlab.current_boot(vm)["boot"]
    t = time.time()
    r = vmlab.ssh(vm, "sudo bash -s", input=script, check=False, timeout=900)
    return {"fault": name, "params": p, "reboot": reboot, "exit": r.returncode, "output": r.stdout,
            "injected_at": t, "boot_before": boot_before}
