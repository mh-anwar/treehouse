# Making the owner's laptop faster (instructions for an AI agent)

A running list of changes that made real Linux laptops faster, quieter, cooler or last longer on battery. Use it
when you run on the owner's own laptop (for example while installing treehouse from it, INSTALL.md step 0), or
when they ask. Add to it whenever you find something that helps: what it is, why, a measured number if you have
one, which hardware it applies to, and the risk. Write it for every laptop, never about one person's machine.

## Rules
- **Suggest, don't change.** Read what's set now, then tell the owner in plain words what you'd change, what it
  gains and what it costs. Change something only after they say yes, one change at a time.
- **Light reads only.** It's their working machine: no full-disk scans, no long benchmarks, nothing that reads a
  whole drive, without asking first.
- **Check the live value, not the config file**, after each change and again after a restart. Settings that were
  "applied" often aren't in effect (a power tool or driver resets them later).
- Before removing disk swap, check whether hibernation uses it (`grep resume /proc/cmdline /etc/initramfs-tools/conf.d/* 2>/dev/null`,
  `systemctl status hibernate.target`). Without it, hibernation breaks silently.
- Never turn off accessibility services (screen reader, `at-spi`) for someone who uses them.

## 1. Look for problems first (biggest wins, no settings)
| Check | How | What it found on a real laptop |
|---|---|---|
| A runaway process | `top -o %CPU` for a minute; one process pinning a core | A stuck phone-sync daemon held a whole core for over an hour at 78 °C while the all-core average showed 4% |
| Airflow when docked | Lid closed on a dock, fan loud | Opening the lid (screen off) dropped the CPU from 84 to 59 °C on a laptop that vents through the hinge |
| Battery health | `upower -i $(upower -e \| grep BAT)`: energy-full vs energy-full-design | A pack at ~45% health was replaced; the new one ran 8 h at ~6 W. Suggest replacing below ~60% |
| SSD health | `sudo smartctl -a /dev/nvme0` (media errors, spare) | |
| BIOS age | `sudo dmidecode -s bios-version`, vendor's site or `fwupdmgr get-updates` | An old BIOS left CPPC off on an AMD laptop, so Linux couldn't use `amd-pstate-epp`; updating fixed it. Keep it on AC power and have the disk-encryption recovery key ready |
| RAM | `free -h`, zram/swap use | 16 GB with ~4 GB in zram all day: a RAM upgrade (where there are slots) beat any setting |
| Desktop leaks | Count new processes per second at idle (`sudo perf stat -e sched:sched_process_fork -a sleep 10`, or watch `ps` counts) | A status-bar script leaked watchers on reload: 35 new processes/s at idle down to 11 after the fix |
| Compositor | Is picom (or another X11 compositor) running on integrated graphics? | Turning picom off: GPU interrupts 937 to 363/s, ~237 MB graphics memory freed, fan ~1000 RPM lower. Use the driver's TearFree instead (amdgpu `TearFree "true"`) |

## 2. Safe for most laptops
Each needs sudo unless it says otherwise.
- **Faster boot:** `GRUB_TIMEOUT=0`, `GRUB_TERMINAL=console`, drop `splash`; disable services nobody uses
  (`binfmt-support`, `networkd-dispatcher`, `cups-browsed`, `sysstat`, `whoopsie`; CUPS and Avahi can start on
  demand). Measured 27.9 to 22.3 s total. Keep `thermald` on Intel. Cost: harder to reach the boot menu.
- **Remove kdump** where the distro enables it (`kdump-tools`): frees the RAM it reserves (512 MB on one laptop).
  Cost: no kernel crash dumps.
- **One early out-of-memory killer:** earlyoom with `-m 5 -s 10` and `--avoid` for the desktop's core processes,
  `systemd-oomd` masked. The default waited for tens of GB of swap; `-s 60` was still too late.
- **Cap system logs:** `SystemMaxUse=200M` in a `journald.conf.d` drop-in (logs had grown to ~570 MB).
- **`noatime`** on ext4 SSD mounts: fewer writes, no real downside.
- **Clean up:** old `node_modules`, Docker build cache and unused images, npm/uv/browser caches, leftover SDKs.
  Freed 60+ GB on one laptop. Never prune Docker volumes; ask before emptying Trash.
- **Screen off after locking** (60 s): check DPMS isn't disabled by an old Xorg file (`xset q`).

## 3. After checking the hardware and how they use it
- **Lid and sleep in a bag:** in a `logind.conf.d` drop-in `HandleLidSwitch=suspend`,
  `HandleLidSwitchExternalPower=suspend`, `HandleLidSwitchDocked=ignore`, `LidSwitchIgnoreInhibited=yes`; udev
  rules turning off USB/I2C wakeup if logs show it waking every few minutes. Cost: USB devices can't wake it, and
  closing the lid stops running jobs.
- **Turbo follows the charger:** a udev rule on power-supply change writes `/sys/devices/system/cpu/cpufreq/boost`
  (AMD) or `intel_pstate/no_turbo` (Intel), energy preference `performance` on AC, `balance_power` on battery.
  About +1 h of battery (estimate). Cost: slower builds on battery.
- **PCI runtime power saving:** udev `ATTR{power/control}="auto"` for PCI devices, in place of
  `powertop --auto-tune` at boot (that took 2.2 s and overwrote SSD and Wi-Fi settings). Cost: an occasional
  flaky device; exclude it.
- **`pcie_aspm.policy=powersupersave`** kernel option: lower idle power. Some SSDs and Wi-Fi cards misbehave;
  test sleep and Wi-Fi after.
- **Wi-Fi and panel power saving on battery only** (`iw dev <if> set power_save on`; amdgpu
  `panel_power_savings`), switched by a NetworkManager dispatcher hook.
- **zram swap:** `zram-tools` with `PERCENT=50`, `PRIORITY=100`, `vm.swappiness=150`, `vm.page-cluster=0`. zstd
  compresses ~3x, lz4 ~1.6x but is faster: zstd for 16 GB or less. Mind hibernation (Rules) before dropping disk swap.
- **Smoother memory reclaim (16 GB+):** `vm.vfs_cache_pressure=50`, `vm.watermark_boost_factor=0`,
  `vm.watermark_scale_factor=125`, `vm.compaction_proactiveness=0`, transparent hugepages for shared memory
  `advise`, `khugepaged/defrag=0`.
- **Fixed write-buffer limits** (most useful on SSDs without DRAM and lots of RAM): `vm.dirty_background_bytes=67108864`,
  `vm.dirty_bytes=268435456`. The percentage defaults let 1.5-3 GB flush at once.
- **Unused desktop services:** file indexer (`localsearch`/`tracker`, ~340 MB), `speech-dispatcher`, telemetry
  services, VPN apps that run all the time (start on demand). Docker off at boot on a laptop if they only use it now
  and then (`systemctl disable docker`; it starts by socket or by hand).
- **Kernel options:** `iommu=pt`, `preempt=full`, `teo` idle governor (`cpuidle.governor=teo`). Small, unmeasured.
- **AMD integrated graphics:** `amdgpu.sg_display=1`; hardware video decoding (`mesa-va-drivers`, Firefox
  `media.ffmpeg.vaapi.enabled`). Intel needs `intel-media-va-driver` instead.
- **Network:** BBR with `fq`, `net.ipv4.tcp_slow_start_after_idle=0`, `tcp_notsent_lowat=131072`,
  `tcp_fastopen=3`. Intel AX2xx Wi-Fi: `iwlmvm power_scheme=1` on AC (more power use).
- **NVMe:** scheduler `none`, `rq_affinity=2`, weekly `fstrim.timer` on. `nvme.poll_queues` didn't help (normal
  ext4 I/O doesn't poll) and cost interrupt queues.
- **Browsers (no sudo):** Firefox in-memory cache (`browser.cache.memory.capacity` 512 MB, disk cache off), session
  saves every 60 s; with 32 GB, keep several processes per site and the back/forward cache (one process per site
  saved memory but felt slow). Chrome/Brave: disk cache in `/tmp` via a wrapper script; Ubuntu's launchers ignore
  `*-flags.conf`.
- **Developer tools (no sudo except limits):** Rust with `mold` and `sccache`, inotify watches and open-file limits
  524288, nvm loaded lazily in the shell, editor extensions trimmed (94 to 42 halved their disk use), AI plugins and
  MCP servers enabled per project rather than globally.
- **Bluetooth mouse lag:** lower connection interval; too low (6/9) made call audio stutter, 12/24 worked.
- **Noise filter for the mic:** RNNoise (~10% CPU) over DeepFilterNet (~48%).

## 4. Experts only: say the risk plainly, never by default
- **`mitigations=off`:** removes CPU side-channel protections while the browser runs untrusted code. Older
  CPUs gain most (estimates 10-25% on builds, unmeasured here).
- **Raising the CPU power limit** (`ryzenadj` on AMD Ryzen mobile, per-model values): more heat and noise; one
  test hit 100 °C. Only with good cooling, lower limits on battery.
- **`commit=60` on ext4:** a crash can lose up to a minute of writes. Not on a laptop with many unsafe shutdowns
  (`smartctl` "Unsafe Shutdowns").

Turned down after a look: zswap on top of zram (double compression), switching filesystems, BIOS fast boot,
replacing the firewall front end.
