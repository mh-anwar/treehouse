#!/usr/bin/env bash
# sharedbox installer. Safe to re-run (idempotent).
#
#   sudo ./install.sh                    dry run: print what would happen, change nothing
#   sudo ./install.sh --apply            install
#   sudo ./install.sh --apply --admins alice,bob
#   sudo ./install.sh --apply --tools full      preinstalled tools: full (default, recommended, ~3.2 GB of common
#                                               dev tools) or minimal (git, build tools, Python/Node/Go/Rust)
#   sudo ./install.sh --apply --no-tools   skip installing agents/toolchains (sharedbox-tools install later)
#   sudo ./install.sh --apply --mail-to you@gmail.com   where weekly health reports + alerts go
#   sudo ./install.sh --apply --take-over-public-site   run the public site here though another machine runs it
#   install.sh --apply --state-only      NixOS only (the module runs it): state, not files or packages (docs/nixos.md)
#
# This script never restarts or reconfigures sshd, tailscaled or the firewall, and never restarts networking. The
# one network change: Wi-Fi moves from netplan's single-dongle config to treehouse's any-dongle one (sharedbox-netguard
# wifi-setup, rolled back by itself if the link doesn't come back). One opt-in addition: with RECOVERY_SSH=on,
# remote recovery adds its own ufw allow rules for the other machines' addresses (never removes or changes others).
# It never changes limits of existing users. It installs files, creates the `friends`
# group, a `sharedbox` system user and an `sbshared` system user/group (shared servers), runs `systemctl daemon-reload`
# and starts its own units.
set -euo pipefail
# install.sh runs the checkout's Python helpers as root: never leave root-owned __pycache__ folders in
# the (account-owned) checkout, which would block that account's own git and Python later
export PYTHONDONTWRITEBYTECODE=1

APPLY=0
ADMINS=""
TOOLS=1
CODE_TO=""     # --code-to DIR: only copy the code to DIR/lib/sharedbox and DIR/share/sharedbox (the NixOS package)
STATE_ONLY=0   # --state-only: NixOS, where the package and the module provide files and units (docs/nixos.md)
PROFILE=""
MAIL_TO=""
TAKE_OVER=()   # --take-over-public-site: start the tunnel connector here even though another machine runs it
while [[ $# -gt 0 ]]; do
    case $1 in
        --apply) APPLY=1 ;;
        --admins) ADMINS=$2; shift ;;
        --no-tools) TOOLS=0 ;;
        --state-only) STATE_ONLY=1; TOOLS=0 ;;
        --code-to) CODE_TO=$2; shift ;;
        --tools) PROFILE=$2; shift
                 [[ $PROFILE == full || $PROFILE == minimal ]] || { echo "--tools: full or minimal" >&2; exit 2; } ;;
        --mail-to) MAIL_TO=$2; shift ;;
        --take-over-public-site) TAKE_OVER=(--take-over) ;;
        -h|--help) sed -n '2,18p' "$0"; exit 0 ;;
        *) echo "unknown argument: $1" >&2; exit 2 ;;
    esac
    shift
done

SRC=$(cd "$(dirname "$0")" && pwd)
LIB=/usr/lib/sharedbox SHARE=/usr/share/sharedbox ETC=/etc/sharedbox STATE=/var/lib/sharedbox

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33mwarning:\033[0m %s\n' "$*" >&2; }
do_() {
    if [[ $APPLY == 1 ]]; then "$@"; else printf '    would run: %s\n' "$*"; fi
}

# treehouse's code: lib/ and bin/ into LIB, share/ into SHARE. The NixOS package runs this too (--code-to), so the
# file list lives in one place.
install_code() {
    do_ install -d -m 755 "$LIB" "$SHARE"
    # every module in lib/ (a list here once missed a new one, and `box` failed on import)
    for f in "$SRC"/lib/sb*.py; do do_ install -m 644 "$f" "$LIB/$(basename "$f")"; done
    for f in box sharedbox-admin sharedbox-janitor sharedbox-web sharedbox-tools sharedbox-health sharedbox-update \
             sharedbox-gate sharedbox-tune sharedbox-backup sharedbox-checkq sharedbox-recovery \
             sharedbox-netguard sharedbox-wifi-guard; do
        do_ install -m 755 "$SRC/lib/$f" "$LIB/$f"
    done
    # shell helpers (bin/: not Python, so they stay out of lib/'s lint and compile checks)
    for f in sharedbox-docker sharedbox-heavy sharedbox-agent-guard; do do_ install -m 755 "$SRC/bin/$f" "$LIB/$f"; done
    do_ install -m 755 "$SRC/lib/sharedbox-cmd-guard" "$LIB/sharedbox-cmd-guard"  # Python, so it lives in lib/
    do_ install -m 644 "$SRC/share/AGENTS.md" "$SHARE/AGENTS.md"
    do_ install -m 644 "$SRC/share/HELP.md" "$SHARE/HELP.md"
    # remote recovery (docs/recovery.md): GRUB fallback entries, dracut modules, helper scripts; `sharedbox-recovery
    # setup` below puts them in place
    do_ rm -rf "$SHARE/recovery"
    do_ cp -r "$SRC/share/recovery" "$SHARE/recovery"
    do_ chmod -R u=rwX,go=rX "$SHARE/recovery"
    do_ install -m 644 "$SRC/docs/recovery.md" "$SHARE/recovery.md"
    do_ install -m 755 "$SRC/share/cloudflare-setup.sh" "$SHARE/cloudflare-setup.sh"
    do_ install -m 644 "$SRC/share/skills-follow.py" "$SHARE/skills-follow.py"
    # crash-review rules for every crash watcher (lib/sbcrash.py, a laptop's watchdog); copied to each account's
    # ~/.local/share/treehouse/crash-review by the T3 tick, and to the laptop by skills-follow.py
    do_ install -d -m 755 "$SHARE/crash-review"
    do_ install -m 644 "$SRC/share/crash-review/RULES.md" "$SRC/share/crash-review/dedupe_key.py" \
        "$SRC/share/crash-review/T3-LINKS.md" "$SHARE/crash-review/"
    do_ rm -rf "$SHARE/skel"
    do_ cp -r "$SRC/share/skel" "$SHARE/skel"
    do_ chmod -R u=rwX,go=rX "$SHARE/skel"
    do_ rm -rf "$SHARE/skills"
    do_ cp -r "$SRC/share/skills" "$SHARE/skills"   # the shared skill catalog (`box skills`)
    do_ chmod -R u=rwX,go=rX "$SHARE/skills"
    do_ rm -rf "$SHARE/team"
    do_ cp -r "$SRC/share/team" "$SHARE/team"   # team mode: crew prompts (`box team crew`)
    do_ chmod -R u=rwX,go=rX "$SHARE/team"
}
if [[ -n $CODE_TO ]]; then
    LIB=$CODE_TO/lib/sharedbox SHARE=$CODE_TO/share/sharedbox APPLY=1
    install_code
    exit 0
fi

# ---------- preflight (read-only) ----------
say "preflight"
[[ $EUID == 0 ]] || { echo "run with sudo" >&2; exit 1; }

# ---------- if the install fails: report it upstream ----------
# Everything below is logged. On a failure, lib/sbreport.py files a GitHub issue on the treehouse repo (as the
# person who ran sudo, with their GitHub CLI; or prints a prefilled link), scrubbed of hostnames, accounts, IPs,
# emails, domains and secrets. UPSTREAM_ISSUES=off in sharedbox.conf (or SHAREDBOX_NO_REPORT=1) turns it off.
UPSTREAM_REPO=mh-anwar/treehouse
INSTALL_LOG=$(mktemp /tmp/treehouse-install.XXXXXX.log)
chmod 644 "$INSTALL_LOG"
exec > >(tee -a "$INSTALL_LOG") 2>&1
on_exit() {
    local rc=$?
    [[ $rc == 0 || -n ${SHAREDBOX_NO_REPORT:-} ]] && { rm -f "$INSTALL_LOG"; return; }
    [[ $APPLY == 1 ]] && count_install install-failed
    local mode="--apply"; [[ $APPLY == 1 ]] || mode="(dry run)"
    local who=${SUDO_USER:-root} line=${FAILED_LINE:-?}
    local desc="install.sh $mode failed with exit code $rc near line $line: $(tail -n 3 "$INSTALL_LOG" | tr '\n' ' ')"
    echo
    say "the install failed; reporting it to the treehouse project (personal details removed):"
    if [[ $who != root ]]; then
        runuser -u "$who" -- env HOME="$(getent passwd "$who" | cut -d: -f6)" SHAREDBOX_CONF="$ETC/sharedbox.conf" \
            python3 -I "$SRC/lib/sbreport.py" \
            "$desc" --log "$INSTALL_LOG" --title "install.sh failed: exit $rc near line $line" || true
    else
        SHAREDBOX_CONF="$ETC/sharedbox.conf" python3 -I "$SRC/lib/sbreport.py" "$desc" --log "$INSTALL_LOG" \
            --title "install.sh failed: exit $rc near line $line" || true
    fi
    say "full log: $INSTALL_LOG"
}
trap 'FAILED_LINE=$LINENO' ERR
trap on_exit EXIT

# How many machines run treehouse: a plain download of an empty file from the repo's "install-counter"
# release (GitHub counts downloads per file; nothing else is sent). Once per machine on the first successful
# install ("install"), and on a failed --apply ("install-failed"). Updates don't count.
count_install() {
    command -v curl >/dev/null || return 0
    curl -fsSL --max-time 5 -o /dev/null \
        "https://github.com/$UPSTREAM_REPO/releases/download/install-counter/$1" 2>/dev/null || true
}
command -v systemctl >/dev/null || { echo "systemd required" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 12))' \
    || { echo "python >= 3.12 required" >&2; exit 1; }
[[ $(stat -fc %T /sys/fs/cgroup) == cgroup2fs ]] || { echo "cgroup v2 required" >&2; exit 1; }
# distro: debian (apt) | arch (pacman) | unknown. Prints what it found + missing tools with the install command.
DISTRO_FAMILY=unknown
eval "$(python3 -I "$SRC/lib/sbdistro.py" shell)"
python3 -I "$SRC/lib/sbdistro.py" preflight
# The NixOS line (RELEASE_LINE): Debian/Ubuntu and Arch machines stay on the 2.4 line. Nothing has changed yet.
if [[ $(cat "$SRC/RELEASE_LINE" 2>/dev/null) == nixos && $DISTRO_FAMILY != nixos ]]; then
    echo "treehouse 3 and later run on NixOS only; this machine stays on the 2.4 line (docs/nixos.md, section 7, moves it)" >&2
    exit 3
fi
if [[ $DISTRO_FAMILY == nixos && $STATE_ONLY == 0 ]]; then
    echo "On NixOS treehouse is a NixOS module, not installed with this script: see docs/nixos.md" >&2
    echo "(sudo nix run github:mh-anwar/treehouse#setup)" >&2
    exit 1
fi
[[ $DISTRO_FAMILY != unknown ]] || warn "unsupported distro: package installs (sharedbox-tools, smartmontools) will fail; install them yourself"
# Where treehouse's own systemd units live and how they are enabled (lib/sbunits.py): /etc/systemd/system +
# systemctl enable everywhere, except on NixOS (that directory is generated and read-only there): units in
# /etc/systemd/system.attached, "enabled" = a Wants= drop-in on the unit's [Install] targets.
UNIT_DIR=$(python3 -I "$SRC/lib/sbunits.py" dir)
sb_enable() { do_ python3 -I "$SRC/lib/sbunits.py" enable "$@"; }
sb_disable() { do_ python3 -I "$SRC/lib/sbunits.py" disable "$@"; }
sb_is_enabled() { python3 -I "$SRC/lib/sbunits.py" is-enabled "$1"; }
for t in setpriv ssh-keygen useradd loginctl du; do
    command -v $t >/dev/null || { echo "missing tool: $t" >&2; exit 1; }
done
if ! command -v tailscale >/dev/null; then
    warn "tailscale not found. Set WEB_BIND in $ETC/sharedbox.conf to an IP"
elif [[ $(sed -n 's/^WEB_BIND=//p' "$ETC/sharedbox.conf" 2>/dev/null | tail -1) =~ ^(tailscale)?$ ]] \
    && [[ -z $(tailscale ip -4 2>/dev/null) ]]; then
    # only when the dashboard binds to Tailscale (the default); WEB_BIND=<IP> doesn't wait for it
    warn "Tailscale isn't signed in yet: the dashboard only starts once it is (tailscale up), and until then its service restarts every 2 minutes"
fi
# sshd: never modified here, only checked. Debian names the unit ssh, Arch sshd; Ubuntu may socket-activate it.
SSHD_UNIT=ssh; systemctl cat ssh.service >/dev/null 2>&1 || SSHD_UNIT=sshd
systemctl is-active -q "$SSHD_UNIT.service" "$SSHD_UNIT.socket" 2>/dev/null \
    || warn "sshd is not running, so friends can't log in. Start it yourself: systemctl enable --now $SSHD_UNIT"
if [[ -d /etc/ssh/sshd_config.d && -r /etc/ssh/sshd_config ]] \
    && ! grep -qiE '^[[:space:]]*Include[[:space:]]+[^[:space:]]*sshd_config\.d/' /etc/ssh/sshd_config; then
    warn "/etc/ssh/sshd_config doesn't Include sshd_config.d/, so drop-ins there are ignored: put AllowGroups/PasswordAuthentication in sshd_config itself"
fi

# read existing config if present, else defaults from the shipped file
conf_get() { sed -n "s/^$1=//p" "${ETC}/sharedbox.conf" 2>/dev/null | tail -1 || true; }
SSH_GROUP=$(conf_get SSH_GROUP); SSH_GROUP=${SSH_GROUP:-ssh-users}
FRIENDS_GROUP=$(conf_get FRIENDS_GROUP); FRIENDS_GROUP=${FRIENDS_GROUP:-friends}
SHARED_USER=$(conf_get SHARED_USER); SHARED_USER=${SHARED_USER:-sbshared}
SHARED_GROUP=$(conf_get SHARED_GROUP); SHARED_GROUP=${SHARED_GROUP:-sbshared}
SHARED_DIR=$(conf_get SHARED_DIR); SHARED_DIR=${SHARED_DIR:-/srv/shared}

ALLOW=$(sshd -T 2>/dev/null | sed -n 's/^allowgroups //p' || true)
if [[ -n $ALLOW ]] && ! tr ' ' '\n' <<<"$ALLOW" | grep -qx "$SSH_GROUP"; then
    warn "sshd AllowGroups is '$ALLOW' and doesn't include SSH_GROUP=$SSH_GROUP. Friends couldn't log in."
    warn "set SSH_GROUP in $ETC/sharedbox.conf to one of those groups. (sshd is not modified by this installer.)"
fi
getent group "$SSH_GROUP" >/dev/null || warn "group $SSH_GROUP does not exist; it will be created"

# Retired security daemons: clean up on every update, including units left by older installs.
for unit in sharedbox-trap sharedbox-canary; do
    sb_disable --now "$unit.service" 2>/dev/null || true
    do_ rm -f "$UNIT_DIR/$unit.service" "/usr/lib/systemd/system/$unit.service" \
        "$LIB/$unit" "/usr/local/sbin/$unit"
done
do_ python3 -I "$SRC/lib/sbretired.py" "$ETC/sharedbox.conf" "$STATE"
do_ rm -rf "$STATE/trap" "$STATE/alerts"
do_ rm -f "$STATE/canary.jsonl" "$STATE/canary-planted.json"
do_ systemctl daemon-reload

# ---------- accounts ----------
say "groups and service user"
getent group "$FRIENDS_GROUP" >/dev/null || do_ groupadd "$FRIENDS_GROUP"
getent group "$SSH_GROUP" >/dev/null || do_ groupadd "$SSH_GROUP"
getent passwd sharedbox >/dev/null || do_ useradd --system --no-create-home --home-dir /nonexistent \
    --shell /usr/sbin/nologin --user-group sharedbox
# shared servers (box shared) run as SHARED_USER: no login, not in FRIENDS_GROUP/SSH_GROUP. Friends and admins
# join SHARED_GROUP (sharedbox-admin shared-sync below, and on every new account) to edit the code.
getent group "$SHARED_GROUP" >/dev/null || do_ groupadd --system "$SHARED_GROUP"
getent passwd "$SHARED_USER" >/dev/null || do_ useradd --system --no-create-home --home-dir "$SHARED_DIR" \
    --shell /usr/sbin/nologin --gid "$SHARED_GROUP" "$SHARED_USER"

# ---------- files ----------
if [[ $STATE_ONLY == 1 ]]; then
say "files: from the NixOS package (state only)"
do_ install -d -m 755 "$ETC"
# settings fixed by the NixOS configuration: a marked block at the end of sharedbox.conf, so every reader
# (Python, the shell helpers, this script) sees them and the last one wins (lib/sbcommon.py write_nix_block)
[[ -e $ETC/sharedbox.conf ]] || do_ install -m 644 "$SRC/etc/sharedbox.conf" "$ETC/sharedbox.conf"
do_ env SHAREDBOX_CONF="$ETC/sharedbox.conf" PYTHONPATH="$SRC/lib" python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import sbcommon; sbcommon.write_nix_block()' "$SRC/lib"
do_ env SHAREDBOX_LIB="$LIB" python3 -I -c 'import os, sys; sys.path.insert(0, os.environ["SHAREDBOX_LIB"]); import sbteam; sbteam.lock_all_repos()' \
    || warn "could not lock down the team repositories' hooks"
else
say "files"
do_ install -d -m 755 "$ETC"
install_code
do_ install -m 644 "$SRC/share/profile.sh" /etc/profile.d/sharedbox.sh
do_ install -d -m 755 /srv/teams              # team mode: root creates /srv/teams/NAME (member ACLs)
# every team: repo.git immutable (a sticky folder where the filesystem can't), its top root's with only what a bare
# repo holds (a member could otherwise run code as teammates who push); a repo.git a member put there goes to the
# trash and an empty locked one replaces it
do_ env SHAREDBOX_LIB="$LIB" python3 -I -c 'import os, sys; sys.path.insert(0, os.environ["SHAREDBOX_LIB"]); import sbteam; sbteam.lock_all_repos()' \
    || warn "could not lock down the team repositories' hooks"
# box tuning (etc/sysctl-*.conf, `sharedbox-tune`): additive, applied live, nothing restarted. `box tune` checks it.
for f in "$SRC"/etc/sysctl-*.conf; do
    n=$(basename "$f" .conf); do_ install -m 644 "$f" "/etc/sysctl.d/60-sharedbox-${n#sysctl-}.conf"
done
do_ sh -c "printf 'tcp_bbr\\n' > /etc/modules-load.d/sharedbox-bbr.conf"
# T3 Code telemetry off for every account: a shared box doesn't send users' usage out. environment.d reaches every user manager started from
# now on (the owner's own t3code.service too); running managers get it now, for their next T3 start. Restarts nothing.
do_ install -d -m 755 /etc/environment.d
do_ sh -c "printf 'T3CODE_TELEMETRY_ENABLED=false\\n' > /etc/environment.d/60-sharedbox-t3.conf"
if [[ $APPLY == 1 ]]; then
    for u in $(loginctl list-users --no-legend 2>/dev/null | awk '{print $2}'); do
        systemctl --user -M "$u@" set-environment T3CODE_TELEMETRY_ENABLED=false 2>/dev/null || true
    done
fi
do_ sh -c "modprobe tcp_bbr 2>/dev/null; for f in /etc/sysctl.d/60-sharedbox-*.conf; do sysctl -q -p \"\$f\"; done" \
    || warn "some box tuning settings didn't apply (see /etc/sysctl.d/60-sharedbox-*.conf); the rest did"
# wired internet on any port (etc/netplan-wired.yaml): DHCP for every en* port, never pinned to a MAC address.
# Wi-Fi files are left alone. Applied with `netplan generate` + `networkctl reload`, never `netplan apply` (that can
# drop the Wi-Fi link, the only link on some boxes). `box tune` reports a wired port with no DHCP config.
if command -v netplan >/dev/null 2>&1 && [[ -d /etc/netplan ]]; then
    if ! cmp -s "$SRC/etc/netplan-wired.yaml" /etc/netplan/90-treehouse-wired.yaml; then
        do_ install -m 600 "$SRC/etc/netplan-wired.yaml" /etc/netplan/90-treehouse-wired.yaml
        do_ sh -c 'netplan generate && { ! command -v networkctl >/dev/null 2>&1 || \
            ! systemctl is-active --quiet systemd-networkd || networkctl reload; }' \
            || warn "netplan didn't take the wired-port config (/etc/netplan/90-treehouse-wired.yaml); see \`box tune\`"
    fi
fi
# network self-recovery, part 1 (sharedbox-netguard; part 2 under "systemd units"): Wi-Fi for any USB dongle. netplan's
# networkd backend only takes Wi-Fi by interface name, and a dongle's name is wlx + its MAC, so another dongle got no
# Wi-Fi. treehouse's own networkd file matches wl* (DHCP, route metric 600 so a cable wins), and a udev rule starts
# sharedbox-wifi@<iface> (the supplicant) whenever a Wi-Fi interface appears: boot, replug, driver reset. Only where
# systemd-networkd runs the network and NetworkManager doesn't (NetworkManager handles replugging itself).
# `networkctl reload` only picks up the new file; netplan's files naming an interface still win, so nothing changes
# for a running link until wifi-setup (part 2) moves the Wi-Fi over.
fi   # STATE_ONLY
NETWORKD=0
if [[ $STATE_ONLY == 0 && $DISTRO_FAMILY != nixos ]] && command -v networkctl >/dev/null 2>&1 && systemctl is-active --quiet systemd-networkd \
    && ! systemctl is-active --quiet NetworkManager; then NETWORKD=1; fi
if [[ $NETWORKD == 1 ]]; then
    do_ install -d -m 755 "$ETC/wifi" /etc/systemd/network
    if ! cmp -s "$SRC/etc/networkd-wifi.network" /etc/systemd/network/80-sharedbox-wifi.network; then
        do_ install -m 644 "$SRC/etc/networkd-wifi.network" /etc/systemd/network/80-sharedbox-wifi.network
        do_ networkctl reload || warn "systemd-networkd didn't reload; the any-dongle Wi-Fi config applies at the next boot"
    fi
    if ! cmp -s "$SRC/etc/udev-wifi.rules" /etc/udev/rules.d/99-sharedbox-wifi.rules; then
        do_ install -m 644 "$SRC/etc/udev-wifi.rules" /etc/udev/rules.d/99-sharedbox-wifi.rules
        do_ udevadm control --reload || true
    fi
fi
if [[ ! -e $ETC/sharedbox.conf ]]; then
    do_ install -m 644 "$SRC/etc/sharedbox.conf" "$ETC/sharedbox.conf"
    if [[ -n $ADMINS ]]; then do_ sed -i "s/^ADMIN_USERS=.*/ADMIN_USERS=$ADMINS/" "$ETC/sharedbox.conf"; fi
    if [[ -n $PROFILE ]]; then do_ sed -i "s/^TOOLS_PROFILE=.*/TOOLS_PROFILE=$PROFILE/" "$ETC/sharedbox.conf"; fi
else
    if [[ -n $PROFILE ]]; then  # an explicit choice on a re-run: set it (appended when the old conf lacks the key)
        if grep -q '^TOOLS_PROFILE=' "$ETC/sharedbox.conf"; then
            do_ sed -i "s/^TOOLS_PROFILE=.*/TOOLS_PROFILE=$PROFILE/" "$ETC/sharedbox.conf"
        else do_ sh -c "echo 'TOOLS_PROFILE=$PROFILE' >> '$ETC/sharedbox.conf'"; fi
    fi
    say "keeping existing $ETC/sharedbox.conf (new settings use built-in defaults; see $SRC/etc/sharedbox.conf)"
    # v2 (2026-11): equal limits, no naps/throttles, 20-day archive. Old boxes wrote the v1 numbers into the conf
    # explicitly, which would override the new defaults, so rewrite them once (marker: $ETC/.v2-limits).
    if [[ ! -e $ETC/.v2-limits ]]; then
        do_ env SHAREDBOX_CONF="$ETC/sharedbox.conf" PYTHONPATH="$SRC/lib" PYTHONDONTWRITEBYTECODE=1 python3 -c '
import re, sbcommon as sb
p = sb.CONF_PATH
gone = ("CPU_QUOTA", "BURST_CPU_QUOTA", "BURST_MEMORY_HIGH", "BALANCE_CPU_BUSY", "BALANCE_MEM_OK_PCT", "BALANCE_MEM_TIGHT_PCT",
        "OOM_SCORE_ADJ", "BUILD_JOBS", "ARTIFACT_TTL_DAYS", "T3_NAP_MINUTES", "T3_IDLE_DAYS", "DOCKER_NAP_MINUTES",
        "HEAVY_SLOTS", "HEAVY_WAIT_MAX_MIN")
lines = open(p).read().splitlines()
out = [("# v1, removed: " + l) if re.match(r"\s*(%s)=" % "|".join(gone), l) else l for l in lines]
open(p + ".v2tmp", "w").write("\n".join(out) + "\n")
import os, shutil
shutil.copymode(p, p + ".v2tmp")
os.replace(p + ".v2tmp", p)
sb.set_config({"MEMORY_HIGH": "16G", "MEMORY_MAX": "17G", "CPU_WEIGHT": "100", "IO_WEIGHT": "100",
               "PROJECT_TTL_DAYS": "20", "CACHE_TTL_DAYS": "30"}, p)
'
        do_ touch "$ETC/.v2-limits"
    fi
    # v3 (2026-11-20): dynamic memory (MEMORY_LOW guaranteed, MEMORY_MAX=auto, no soft limit). A soft limit froze
    # the owner's account for 20 minutes. Rewrite the v2 numbers once; values an owner chose themselves stay.
    if [[ ! -e $ETC/.v3-memory ]]; then
        do_ env SHAREDBOX_CONF="$ETC/sharedbox.conf" PYTHONPATH="$SRC/lib" PYTHONDONTWRITEBYTECODE=1 python3 -c '
import sbcommon as sb
cfg = sb.load_config()
new = {}
if str(cfg.get("MEMORY_HIGH")).upper() in ("16G", "16384M"):
    new["MEMORY_HIGH"] = "infinity"
if str(cfg.get("MEMORY_MAX")).upper() in ("17G", "17408M"):
    new["MEMORY_MAX"] = "auto"
if new:
    sb.set_config(new, sb.CONF_PATH)
'
        do_ touch "$ETC/.v3-memory"
    fi
fi
if [[ -n $MAIL_TO ]]; then
    if grep -q '^MAIL_TO=' "$ETC/sharedbox.conf" 2>/dev/null; then do_ sed -i "s/^MAIL_TO=.*/MAIL_TO=$MAIL_TO/" "$ETC/sharedbox.conf"
    else do_ sh -c "printf '\\n# health email (see sharedbox-health)\\nMAIL_TO=%s\\n' '$MAIL_TO' >> $ETC/sharedbox.conf"; fi
fi
do_ install -d -m 755 /usr/local/bin /usr/local/sbin
do_ ln -sfn "$LIB/box" /usr/local/bin/box
do_ ln -sfn "$LIB/sharedbox-admin" /usr/local/sbin/sharedbox-admin
do_ ln -sfn "$LIB/sharedbox-janitor" /usr/local/sbin/sharedbox-janitor
do_ ln -sfn "$LIB/sharedbox-tools" /usr/local/sbin/sharedbox-tools
do_ ln -sfn "$LIB/sharedbox-health" /usr/local/sbin/sharedbox-health

say "state directory"
do_ install -d -m 755 "$STATE"
do_ install -d -m 700 -o sharedbox -g sharedbox "$STATE/spool"
do_ install -d -m 1753 -g sharedbox "$STATE/requests"   # anyone may drop a request; only root/dashboard can list
# removed features (box heavy queue, T3 naps): their leftovers
[[ -e $STATE/slots ]] && do_ rm -rf "$STATE/slots" "$STATE/t3-seen" "$STATE/t3-naps.json" "$STATE/balance.json"
[[ -e $STATE/users.json ]] || do_ sh -c "echo '{\"users\": {}}' > $STATE/users.json"
[[ -e $STATE/events.jsonl ]] || do_ install -m 644 /dev/null "$STATE/events.jsonl"
do_ install -d -m 755 "$STATE/health"
do_ install -d -m 755 "$STATE/skills"   # skills admins publish with `box skills share`
do_ install -d -m 700 "$STATE/audit"
# public front door: signup invite records, written only by root, readable by sharedbox-gate/-web
do_ install -d -m 750 -g sharedbox "$STATE/gate" "$STATE/gate/invites"
# retired: the signup approval queue and the gate's own login sessions/device links (Funnel mode). Only empty
# folders go; any records left in them are kept.
for old in "$STATE/pending" "$STATE/gate/sessions" "$STATE/gate/logins"; do
    if [[ -d $old ]]; then do_ rmdir "$old" 2>/dev/null || true; fi
done
# `box invite` without sudo: anyone can drop a file, root only acts on files owned by ADMIN_USERS
do_ install -d -m 1733 "$STATE/admin"
do_ install -d -m 711 "$STATE/admin-replies"
# `box shared`: friends and admins drop requests, root acts (only on files owned by them)
do_ install -d -m 1733 "$STATE/shared-drop"
# crashes in treehouse itself (lib/sbcrash.py): any program drops a record, root's tick turns them into incidents
do_ install -d -m 1733 "$STATE/crashes"
do_ install -d -m 711 "$STATE/shared-replies"
[[ -e $STATE/shared.json ]] || do_ sh -c "echo '{}' > $STATE/shared.json"
# root's lock files are 0600 now (sbcommon.open_lock): flock works on a read-only handle, so any account that could
# open one could hold it forever and freeze account changes. Older versions made them 0644, and an fd opened then
# stays valid after a chmod (it could be flock'ed any time later), so a loose one is replaced, not tightened: root's
# next user makes a fresh 0600 file and whatever old fd anyone kept points at nothing. One a root process holds right
# now is left as it is (removing it would let a second root process lock a new file at the same time); it is
# replaced on a later install. /proc/locks names a file as MAJ:MIN:INODE, major and minor in hex.
for d in "$STATE" "$STATE/fed" /opt/sharedbox/agents /run/sharedbox-wifi-standby.lock; do
    [[ -e $d ]] || continue
    while IFS= read -r -d '' f; do
        dev=$(stat -c %d "$f") ino=$(stat -c %i "$f") rootheld=0
        id=$(printf '%02x:%02x:%s' $(( (dev >> 8 & 0xfff) | (dev >> 32 & ~0xfff) )) \
            $(( (dev & 0xff) | (dev >> 12 & ~0xff) )) "$ino")
        for pid in $(awk -v id="$id" '$2 != "->" && $6 == id {print $5}' /proc/locks); do
            [[ $(stat -c %u "/proc/$pid" 2>/dev/null) == 0 ]] && rootheld=1
        done
        if [[ $rootheld == 0 ]]; then do_ rm -f "$f"; fi
    done < <(find "$d" -maxdepth 1 -name '*.lock' -type f -user root -perm /077 -print0)
done
[[ -f /opt/sharedbox/uv-tools/.lock ]] && do_ chmod 600 /opt/sharedbox/uv-tools/.lock
# shared servers' code: members only (it may hold the servers' secrets); the janitor never looks here
do_ install -d -m 750 -o root -g "$SHARED_GROUP" "$SHARED_DIR" "$SHARED_DIR/.trash"
# the code folders belong to SHARED_USER, so git would call friends' checkouts there "dubious ownership"
if command -v git >/dev/null && ! git config --system --get-all safe.directory 2>/dev/null | grep -qxF "$SHARED_DIR/*"; then
    do_ git config --system --add safe.directory "$SHARED_DIR/*"
fi

# ---------- cron/at ----------
# cron/at sessions skip pam_systemd, so friends' jobs would run outside their slice limits.
if [[ $DISTRO_FAMILY == nixos ]]; then
    say "cron/at: none on NixOS (services.cron stays off)"
else
say "cron/at: only root and admins may schedule jobs"
CRON_USERS=$(echo root "$(conf_get ADMIN_USERS)" "$ADMINS" | tr ', ' '\n\n' | sed '/^$/d' | sort -u)
for f in /etc/cron.allow /etc/at.allow; do
    for u in $CRON_USERS; do
        grep -qxF -- "$u" "$f" 2>/dev/null || do_ sh -c 'echo "$1" >> "$2"' _ "$u" "$f"
    done
done
for u in $(getent group "$FRIENDS_GROUP" | cut -d: -f4 | tr ',' ' '); do
    if crontab -l -u "$u" >/dev/null 2>&1; then do_ crontab -r -u "$u"; fi
done
# admins' own servers (`box serve`) and T3 start at boot like friends', not at their first sign-in: linger keeps
# their user manager running from boot (friends get it when their account is made)
for u in $(echo "$(conf_get ADMIN_USERS)" "$ADMINS" | tr ', ' '\n\n' | sed '/^$/d' | sort -u); do
    id -u "$u" >/dev/null 2>&1 || continue
    [[ -e /var/lib/systemd/linger/$u ]] || do_ loginctl enable-linger "$u" \
        || warn "couldn't keep $u's servers running from boot (loginctl enable-linger failed)"
done

fi   # cron/at
# ---------- tools ----------
if [[ $TOOLS == 1 ]]; then
    if [[ $DISTRO_FAMILY == nixos ]]; then
        say "tools: coding agents and toolchains into /opt/sharedbox (system packages come from the NixOS configuration)"
    elif [[ $DISTRO_FAMILY == arch ]]; then
        say "tools: coding agents, toolchains, browser libs (pacman -S --needed only: no -Sy, no system upgrade, no AUR)"
    else
        say "tools: coding agents, toolchains, browser libs (apt install only, no system upgrade)"
    fi
    if [[ ${PROFILE:-$(conf_get TOOLS_PROFILE)} == minimal ]]; then say "  profile: minimal (git, build tools, Python/Node/Go/Rust)"
    else say "  profile: full (~3.2 GB: build headers, Tauri/GTK/WebKit, media and documents, more languages, modern tools)"
    fi
    # Debian/Ubuntu: a fresh image's package lists can be missing or stale, and then about half of the full profile
    # is "not available". Refresh them (only the lists: nothing is upgraded) when none is from the last day; waits
    # while the system's own apt-daily/cloud-init run holds the lists lock.
    if [[ $DISTRO_FAMILY == debian ]]; then
        python3 -I "$SRC/lib/sbdistro.py" refresh-lists $([[ $APPLY == 1 ]] || echo --dry-run) \
            || warn "apt-get update failed: some tools may be skipped"
    fi
    if [[ $APPLY == 1 ]]; then "$LIB/sharedbox-tools" install || warn "some tools failed; rerun: sudo sharedbox-tools install"
    else PYTHONDONTWRITEBYTECODE=1 SHAREDBOX_LIB="$SRC/lib" SHAREDBOX_CONF="$SRC/etc/sharedbox.conf" python3 -I "$SRC/lib/sharedbox-tools" install --dry-run \
        || echo "    would run: sharedbox-tools install"; fi
fi
command -v setfacl >/dev/null || warn "setfacl not found (package acl): files friends add to shared servers may not be group-writable"
# Erlang (full profile) socket-activates epmd on every interface, so anyone on the network can list the Erlang
# nodes here. Local only: Erlang programs on this machine reach it the same way.
if [[ -e /usr/lib/systemd/system/epmd.socket || -e /lib/systemd/system/epmd.socket ]]; then
    if [[ ! -e /etc/systemd/system/epmd.socket.d/60-sharedbox.conf ]]; then
        do_ install -d -m 755 /etc/systemd/system/epmd.socket.d
        do_ sh -c 'printf "%s\n" "# treehouse: epmd only on this machine" "[Socket]" "ListenStream=" \
            "ListenStream=127.0.0.1:4369" > /etc/systemd/system/epmd.socket.d/60-sharedbox.conf'
        do_ systemctl daemon-reload
        # rebind now unless an Erlang node is using epmd (then at the next restart)
        systemctl is-active -q epmd.service 2>/dev/null || do_ systemctl try-restart epmd.socket \
            || warn "epmd keeps listening on every address until the next restart"
    fi
fi
# Retired per-user agent pins (`box updates manual`): request records and notices move from $STATE/agent-pins to
# $STATE/user-state, and every agent launcher is rewritten to follow <pkg>/current. Idempotent; also runs with
# --no-tools (the nightly sharedbox-tools update does the same). Also /etc/t3code/policy.json (T3_CHANNEL).
do_ env SHAREDBOX_LIB="$LIB" python3 -I -c '
import importlib.machinery, importlib.util, os, sys
sys.path.insert(0, os.environ["SHAREDBOX_LIB"])
loader = importlib.machinery.SourceFileLoader("sbtools", os.path.join(os.environ["SHAREDBOX_LIB"], "sharedbox-tools"))
m = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
loader.exec_module(m)
m.sb.migrate_user_state()
cfg = m.sb.load_config()
for name, _ in m.agent_specs(cfg):
    cur = m.current_version(name)
    for binary in (m.agent_bins(name, m.version_dir(name, cur)) if cur else []):
        m.write_shim(cfg, name, binary)
m.t3_policy(cfg, False)
' || warn "could not rewrite the agent launchers; the next sharedbox-tools update does it"

# ---------- systemd ----------
say "systemd units"
# removed units: the busy-box guard (it lowered limits at runtime) and the T3/Docker nap timer (now sharedbox-tick)
for u in sharedbox-guard.timer sharedbox-t3-naps.timer; do
    if [[ -e $UNIT_DIR/$u ]]; then
        sb_disable --now "$u" 2>/dev/null || true
        do_ rm -f "$UNIT_DIR/$u" "$UNIT_DIR/${u%.timer}.service"
    fi
done
do_ install -d -m 755 "$UNIT_DIR"
if [[ $STATE_ONLY == 0 ]]; then
    for u in "$SRC"/systemd/*; do do_ install -m 644 "$u" "$UNIT_DIR/$(basename "$u")"; done
fi
do_ systemctl daemon-reload
if [[ $DISTRO_FAMILY != nixos ]]; then   # NixOS: systemd-oomd and its limits are in the module (nix/parts/memory.nix)
# systemd-oomd: when memory really runs out it stops the process group causing it, instead of everyone's programs
# stalling (each account's slice asks for it in its drop-in). Ubuntu's package also turns it on for every user@
# service at 50%, which stops heavy builds too early: same limit as the slices instead.
# our oomd settings first: the package's own postinst starts systemd-oomd with Ubuntu's 50%/20s otherwise
OOM_LIMIT=$(conf_get OOM_PRESSURE_LIMIT || true); OOM_LIMIT=${OOM_LIMIT:-80%}
OOM_SECS=$(conf_get OOM_PRESSURE_SECONDS || true); OOM_SECS=${OOM_SECS:-30}
do_ mkdir -p /etc/systemd/oomd.conf.d $UNIT_DIR/user@.service.d
printf '# managed by sharedbox (OOM_PRESSURE_SECONDS)\n[OOM]\nDefaultMemoryPressureDurationSec=%ss\n' "$OOM_SECS" \
    | do_ tee /etc/systemd/oomd.conf.d/60-sharedbox.conf >/dev/null
printf '# managed by sharedbox: same as the account slices (OOM_PRESSURE_LIMIT)\n[Service]\nManagedOOMMemoryPressure=kill\nManagedOOMMemoryPressureLimit=%s\n' "$OOM_LIMIT" \
    | do_ tee $UNIT_DIR/user@.service.d/60-sharedbox-oomd.conf >/dev/null
if ! command -v oomctl >/dev/null; then
    case $DISTRO_FAMILY in
        arch) : ;;  # part of systemd there
        unknown|nixos) warn "systemd-oomd not installed; when memory runs out the box may freeze instead of stopping one thing" ;;
        *) do_ apt-get install -y --no-install-recommends systemd-oomd \
               || warn "systemd-oomd not installed; when memory runs out the box may freeze instead of stopping one thing" ;;
    esac
fi
# equal limits for every account, the owner's included (16G guaranteed RAM, no CPU cap, equal weight): rewrite
# every slice drop-in, and drop what older versions left (OOM preference for friends, the guard's runtime values)
fi   # oomd
do_ "$LIB/sharedbox-admin" reapply >/dev/null
if [[ $DISTRO_FAMILY != nixos ]] && command -v oomctl >/dev/null; then
    sb_enable systemd-oomd.service 2>/dev/null || true
    do_ systemctl restart systemd-oomd.service || warn "systemd-oomd didn't start; see journalctl -u systemd-oomd"
fi
# shared servers: slice limits, folder owners, SHARED_GROUP = friends + admins (never starts/stops a server)
sb_enable --now sharedbox-provision.path sharedbox-requests.path sharedbox-janitor.timer \
    sharedbox-tools-update.timer sharedbox-tick.timer sharedbox-sweep.timer
# check queue: test runs, type checks, lints and builds take turns (CHECK_SLOTS). A restart continues anything it
# had paused, then picks up the new code.
sb_enable sharedbox-checkq.service
do_ systemctl restart sharedbox-checkq.service || warn "the check queue didn't start (journalctl -u sharedbox-checkq)"
# federation (same accounts on every box in BOXES): a signing key once, then a 5-minute timer that does nothing
# until another box is trusted (sharedbox-admin fed-trust; docs/multibox.md)
do_ "$LIB/sharedbox-admin" fed-init
# nightly self-update (sharedbox-update --auto): only with UPDATE_SOURCE set; AUTO_UPDATE=0 keeps the button only
if [[ $(conf_get AUTO_UPDATE) =~ ^(0|no|off|false)$ ]]; then
    sb_disable --now sharedbox-autoupdate.timer 2>/dev/null || true
else
    sb_enable --now sharedbox-autoupdate.timer
fi
sb_enable --now sharedbox-fed.timer
# backups to a second drive (sharedbox-backup): off until BACKUP_DIR is set. A hand-made restic setup in
# /etc/treehouse-backup is taken over first (same repository and password; its timer and script go).
do_ "$LIB/sharedbox-backup" adopt || warn "the hand-made backup wasn't taken over (see sharedbox-backup adopt)"
if [[ -n $(conf_get BACKUP_DIR) || -n $(conf_get BACKUP_SERVE_DIR) ]]; then
    if ! command -v restic >/dev/null; then
        case $DISTRO_FAMILY in
            arch) do_ pacman -S --needed --noconfirm restic || warn "restic not installed: backups can't run" ;;
            unknown) warn "install restic: backups can't run without it" ;;
            nixos) warn "add restic to the NixOS configuration: backups can't run without it" ;;
            *) do_ apt-get install -y --no-install-recommends restic || warn "restic not installed: backups can't run" ;;
        esac
    fi
fi
if [[ -n $(conf_get BACKUP_DIR) ]]; then
    sb_enable --now sharedbox-backup.timer
else
    sb_disable --now sharedbox-backup.timer 2>/dev/null || true
fi
# keeping other machines' backups (`box backup serve`, BACKUP_SERVE_DIR): rest-server on the Tailscale address,
# append-only, as its own system user, plus its daily prune and the 10-minute check that notes arrivals. Off (units disabled, data and sign-ins kept) while BACKUP_SERVE_DIR is empty.
if [[ -n $(conf_get BACKUP_SERVE_DIR) ]]; then
    do_ "$LIB/sharedbox-backup" serve apply || warn "the backup server for other machines didn't start (sudo sharedbox-backup serve apply)"
else
    sb_disable --now sharedbox-backup-serve.service sharedbox-backup-prune.timer \
        sharedbox-backup-check.timer 2>/dev/null || true
fi
# Wi-Fi standby's own check (sharedbox-wifi-guard, every 15 s and 5 s after boot): brings the Wi-Fi back the moment
# the cable or Tailscale stops working, net-guard stops renewing the standby, or after a restart. Always on, also with
# NET_GUARD=0: it does nothing (no pings) unless the Wi-Fi is on standby. Started before net-guard, which never
# starts a standby while this timer isn't active.
sb_enable --now sharedbox-wifi-guard.timer
# network self-recovery, part 2: net-guard checks the network every 30 s and fixes it step by step (links,
# Wi-Fi supplicant, networkd + tailscaled, a USB re-plug of a wedged dongle; a reboot only after 20 min with no
# working link, at most every 6 h, never during apt/dpkg). NET_GUARD=0 turns it off.
if [[ $(conf_get NET_GUARD) =~ ^(0|no|off|false)$ ]]; then
    sb_disable --now sharedbox-netguard.timer 2>/dev/null || true
else
    sb_enable --now sharedbox-netguard.timer
fi
# Then the Wi-Fi moves from netplan's MAC-named config to the any-dongle one. On a Wi-Fi-only box this is the one step
# that briefly drops the link, so it runs as its own unit (an install over SSH losing its session can't stop it
# halfway) and puts netplan's config back by itself if the Wi-Fi isn't working again within 90 s.
if [[ $NETWORKD == 1 ]] && command -v netplan >/dev/null 2>&1; then
    do_ systemctl reset-failed sharedbox-wifi-setup.service 2>/dev/null || true
    do_ systemd-run --wait --collect --quiet --unit=sharedbox-wifi-setup -p SyslogIdentifier=sharedbox-netguard \
        "$LIB/sharedbox-netguard" wifi-setup \
        || warn "Wi-Fi still uses netplan's config for one dongle (see \`box tune\`; journalctl -t sharedbox-netguard)"
fi
sb_enable sharedbox-tune.service   # every boot; applied right now too (--install: may add earlyoom).
# Also the no-freeze step: hardware watchdog armed via systemd, earlyoom; kernel panic/lockup -> reboot is in
# etc/sysctl-nofreeze.conf above. Nothing restarts but earlyoom itself; never reboots.
do_ "$LIB/sharedbox-tune" apply --install || warn "box tuning (sharedbox-tune apply) didn't fully apply; see \`box tune\`"
# Remote recovery: the startup chain is checked before every restart; a startup that hangs restarts and GRUB
# falls back (safe mode, previous kernel, rescue); with RECOVERY_SSH=on the other machines can log in over the
# LAN when Tailscale is down (its own SSH server and firewall rules, nothing else changes). Rebuilds GRUB's menu,
# rolled back by itself if the menu stops parsing. Never reboots. RECOVERY=off removes it (docs/recovery.md).
do_ "$LIB/sharedbox-recovery" setup || warn "remote recovery didn't fully set up (sudo sharedbox-recovery status)"
do_ systemctl try-restart sharedbox-sata-watch.service   # runs the new code; only watches mounts, changes nothing else
do_ systemctl restart sharedbox-janitor.timer sharedbox-tools-update.timer   # pick up schedule changes
do_ systemctl restart sharedbox-provision.path   # pick up new watch paths (it only watches; nothing is interrupted)
# Telegram bot: only once the owner has given it a token (dashboard Settings, or sharedbox-admin telegram setup)
if [[ -e $ETC/telegram-token ]]; then
    sb_enable sharedbox-telegram.service
    do_ systemctl restart sharedbox-telegram.service || warn "the Telegram bot didn't start (journalctl -u sharedbox-telegram)"
elif sb_is_enabled sharedbox-telegram.service 2>/dev/null || systemctl is-active -q sharedbox-telegram.service 2>/dev/null; then
    # the token went (moved to another machine with the main role): only one machine may poll the bot, and the
    # unit's ConditionPathExists only stops the next start, not the one running now
    sb_disable --now sharedbox-telegram.service
fi
sb_enable sharedbox-web.service
do_ systemctl restart sharedbox-web.service
# public front door: its own unit, only on when PUBLIC_URL is set. Friends' T3 services are not touched.
PUBLIC_URL=$(conf_get PUBLIC_URL); GATE_PORT=$(conf_get GATE_PORT); GATE_PORT=${GATE_PORT:-8091}
PUBLIC_MODE=$(conf_get PUBLIC_MODE); PUBLIC_MODE=${PUBLIC_MODE,,}   # same as sbcommon: case-insensitive
GATE_DROPIN=$UNIT_DIR/sharedbox-gate.service.d/cloudflare.conf
CF_ENV=/etc/sharedbox/cloudflared.env
if [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare ]]; then
    # Cloudflare Tunnel + Access: the gate verifies Access tokens, so it may fetch the signing keys (outbound HTTPS)
    say "public front door: $PUBLIC_URL via Cloudflare Tunnel + Access -> sharedbox-gate on 127.0.0.1:$GATE_PORT"
    do_ install -d -m 755 "$(dirname "$GATE_DROPIN")"
    do_ sh -c "printf '# managed by sharedbox (PUBLIC_MODE=cloudflare): the gate fetches Cloudflare Access signing keys\n[Service]\nIPAddressDeny=\n' > $GATE_DROPIN"
    do_ systemctl daemon-reload
fi
if [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare ]]; then
    sb_enable sharedbox-gate.service
    do_ systemctl restart sharedbox-gate.service
else
    # Tailscale Funnel mode is gone: only Cloudflare Tunnel + Access may serve the gate publicly
    [[ -z $PUBLIC_URL ]] || warn "public access disabled: PUBLIC_URL is set but PUBLIC_MODE isn't cloudflare (sudo bash $SHARE/cloudflare-setup.sh)"
    sb_disable --now sharedbox-gate.service 2>/dev/null || true
fi
# one tunnel connector for the whole fleet: two machines running one would split every request between them, so
# the guard refuses while another machine runs it (its roster says so, or Cloudflare lists a live connector).
# Guard answers: 0 go ahead, 10 another machine runs it, anything else couldn't tell (the connector is left as it is:
# a crash exits 1, and not knowing must never switch the public site off)
CF_GUARD=0
# the owner's sign-in on the public site opens their own T3 only when its port is set here (it's easy to leave
# behind when the public site moves to another machine with the main role)
if [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare && -n $(conf_get CF_OWNER_EMAILS) && -z $(conf_get OWNER_T3_PORT) ]]; then
    warn "public site: the owner's T3 port isn't set, so the owner's sign-in can't open their T3 there; set OWNER_T3_PORT (usually 3773) in $ETC/sharedbox.conf and run the installer again"
fi
if [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare && -e $CF_ENV ]] && command -v cloudflared >/dev/null \
        && [[ $APPLY == 1 ]]; then
    "$LIB/sharedbox-admin" cloudflare guard "${TAKE_OVER[@]}" || CF_GUARD=$?
fi
if [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare && -e $CF_ENV ]] && command -v cloudflared >/dev/null \
        && (( CF_GUARD == 0 )); then
    sb_enable sharedbox-cloudflared.service
    do_ systemctl restart sharedbox-cloudflared.service
    # GitHub's webhook for skills repos past Access (one path; idempotent); without it they pull hourly
    do_ timeout 60 "$LIB/sharedbox-admin" cloudflare hooks || warn "GitHub's webhook path isn't open yet; skills repos pull hourly"
elif [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare && -e $CF_ENV ]] && (( CF_GUARD == 10 )); then
    warn "public site: not started on this machine because another machine runs it (see above; --take-over-public-site takes it over)"
    # and not at the next boot either: an enabled unit would start a second connector then
    if sb_is_enabled sharedbox-cloudflared.service 2>/dev/null; then
        sb_disable --now sharedbox-cloudflared.service
    fi
elif [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare && -e $CF_ENV ]] && (( CF_GUARD != 0 )); then
    warn "public site: couldn't check whether another machine runs it, so it is left as it is here; run the installer again"
elif [[ $PUBLIC_MODE != cloudflare || -z $PUBLIC_URL ]]; then
    if sb_is_enabled sharedbox-cloudflared.service 2>/dev/null; then
        sb_disable --now sharedbox-cloudflared.service
    fi
    if [[ -e $GATE_DROPIN ]]; then do_ rm -f "$GATE_DROPIN"; do_ systemctl daemon-reload; fi
fi

# ---------- health email ----------
REPORT_AT=$(conf_get HEALTH_REPORT_TIME); REPORT_AT=${REPORT_AT:-Mon 09:00}
say "health: metrics every 5 min, urgent check hourly, weekly report $REPORT_AT"
do_ sh -c "printf '[Unit]\\nDescription=sharedbox health: weekly report ($REPORT_AT)\\n\\n[Timer]\\nOnCalendar=${REPORT_AT% *} *-*-* ${REPORT_AT#* }\\nPersistent=true\\nRandomizedDelaySec=5min\\n\\n[Install]\\nWantedBy=timers.target\\n' > $UNIT_DIR/sharedbox-health-report.timer"
do_ systemctl daemon-reload
# A report or alert without email set up goes to the owner's inbox (or the log) and exits 0, so a box without
# MAIL_TO no longer ends up with a failed unit: clear one left from before, and turn the weekly timer back on where it
# was switched off by hand because of that failure (enable --now is what re-enables it on every install/update).
do_ systemctl reset-failed sharedbox-health-report.service sharedbox-health-check.service 2>/dev/null || true
sb_enable --now sharedbox-health-sample.timer sharedbox-health-check.timer sharedbox-health-report.timer
do_ systemctl restart sharedbox-health-report.timer
if ! command -v smartctl >/dev/null; then
    case $DISTRO_FAMILY in
        arch) do_ pacman -S --needed --noconfirm smartmontools \
                  || warn "smartmontools not installed (stale sync db? run a full pacman -Syu); reports won't include disk health" ;;
        unknown) warn "smartmontools not installed; reports won't include disk health. Install it with your package manager" ;;
        nixos) warn "smartmontools not installed; add it to the NixOS configuration (services.smartd)" ;;
        *) do_ env DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends smartmontools \
               || warn "smartmontools not installed; reports won't include disk health" ;;
    esac
fi
if [[ ! -s $(conf_get SMTP_PASSWORD_FILE || true) && ! -s $ETC/smtp-password ]]; then
    warn "email not set up yet: set MAIL_TO in $ETC/sharedbox.conf (or --mail-to), then store a Gmail app password"
    warn "in $ETC/smtp-password the way INSTALL.md step 4 says (a script the owner runs; never pasted into a terminal),"
    warn "then test: sudo sharedbox-health test-email"
fi
# ---------- nightly security updates ----------
# Ubuntu installs security updates daily around 06:00-07:00 by default. Move that to the night so
# updates that need a reboot are applied by the Automatic-Reboot-Time the same night, not a day later.
# Only the two apt timers get a drop-in; apt's own config is not touched and nothing is run now.
# Arch has no unattended-upgrades, and unattended full upgrades are risky there: nothing is installed or
# scheduled. The weekly health email nags about pending updates (checkupdates) and reboot-required instead.
UPGRADE_TIME=$(conf_get APT_UPGRADE_TIME); UPGRADE_TIME=${UPGRADE_TIME:-03:00}
if [[ $DISTRO_FAMILY == arch ]]; then
    say "updates: Arch has NO automatic security updates, and sharedbox doesn't add any (unattended"
    say "  full upgrades can break Arch). Update by hand regularly: read archlinux.org/news, then"
    say "  sudo pacman -Syu, and reboot after kernel updates."
    say "  The weekly health email lists pending updates and says when a reboot is needed."
    command -v checkupdates >/dev/null \
        || warn "checkupdates not found, so the report can't count pending updates: pacman -S --needed pacman-contrib"
elif [[ $DISTRO_FAMILY == nixos ]]; then
    say "updates: NixOS updates come from the machine's configuration; treehouse adds no update timers"
elif [[ $UPGRADE_TIME != off ]] && systemctl cat apt-daily-upgrade.timer >/dev/null 2>&1; then
    LISTS_TIME=$(date -d "$UPGRADE_TIME 30 min ago" +%H:%M)
    say "apt: refresh package lists at $LISTS_TIME, install security updates at $UPGRADE_TIME"
    do_ install -d -m 755 $UNIT_DIR/apt-daily.timer.d $UNIT_DIR/apt-daily-upgrade.timer.d
    do_ sh -c "printf '# sharedbox: nightly, ahead of the auto-reboot time\n[Timer]\nOnCalendar=\nOnCalendar=*-*-* $LISTS_TIME\nRandomizedDelaySec=15min\n' > $UNIT_DIR/apt-daily.timer.d/sharedbox.conf"
    do_ sh -c "printf '# sharedbox: nightly, ahead of the auto-reboot time\n[Timer]\nOnCalendar=\nOnCalendar=*-*-* $UPGRADE_TIME\nRandomizedDelaySec=10min\n' > $UNIT_DIR/apt-daily-upgrade.timer.d/sharedbox.conf"
    do_ systemctl daemon-reload
    do_ systemctl restart apt-daily.timer apt-daily-upgrade.timer
    # unattended-upgrades' own reboot is turned off by sharedbox-tune (apply_updates): treehouse restarts for
    # updates itself, below, after agents are done
fi

# ---------- scheduled reboots ----------
REBOOT_DAYS=$(conf_get SCHEDULED_REBOOT_DAYS)
if [[ -z $(conf_get SCHEDULED_REBOOT_DAYS) ]] && ! grep -q '^SCHEDULED_REBOOT_DAYS=' "$ETC/sharedbox.conf" 2>/dev/null; then
    REBOOT_DAYS=Wed,Sun   # older config without the key: use the shipped default
fi
RB_TIME=$(conf_get REBOOT_TIME); RB_TIME=${RB_TIME:-04:00}
if [[ -n $REBOOT_DAYS ]]; then
    # fire 5 min early: the service warns logged-in users and reboots at RB_TIME
    RB_FIRE=$(date -d "$RB_TIME 5 min ago" +%H:%M)
    say "scheduled reboots: $REBOOT_DAYS at $RB_TIME"
    do_ sh -c "printf '[Unit]\nDescription=sharedbox: scheduled reboot ($REBOOT_DAYS $RB_TIME)\n\n[Timer]\nOnCalendar=$REBOOT_DAYS *-*-* $RB_FIRE\nPersistent=false\n\n[Install]\nWantedBy=timers.target\n' > $UNIT_DIR/sharedbox-reboot.timer"
    do_ systemctl daemon-reload
    sb_enable sharedbox-reboot.timer
    do_ systemctl restart sharedbox-reboot.timer
else
    say "scheduled reboots: off"
    sb_disable --now sharedbox-reboot.timer 2>/dev/null || true
    do_ rm -f $UNIT_DIR/sharedbox-reboot.timer
fi
# updates that need a restart get it the same night at REBOOT_TIME (a minute after the scheduled reboot's slot),
# through the same wait-for-agents path. UPDATE_REBOOT=off: they wait for the next scheduled reboot.
if [[ $(conf_get UPDATE_REBOOT) == off ]]; then
    say "restarts for updates: at the next scheduled reboot"
    sb_disable --now sharedbox-update-reboot.timer 2>/dev/null || true
    do_ rm -f $UNIT_DIR/sharedbox-update-reboot.timer
else
    UR_FIRE=$(date -d "$RB_TIME 4 min ago" +%H:%M)
    say "restarts for updates: nightly at $RB_TIME when an update needs one, once agents are done"
    do_ sh -c "printf '[Unit]\nDescription=sharedbox: nightly restart if an update needs one ($RB_TIME)\n\n[Timer]\nOnCalendar=*-*-* $UR_FIRE\nPersistent=false\n\n[Install]\nWantedBy=timers.target\n' > $UNIT_DIR/sharedbox-update-reboot.timer"
    do_ systemctl daemon-reload
    sb_enable sharedbox-update-reboot.timer
    do_ systemctl restart sharedbox-update-reboot.timer
fi

if [[ $APPLY == 1 ]]; then
    sleep 2
    PORT=$(conf_get WEB_PORT); IP=$(tailscale ip -4 2>/dev/null | head -1 || true)
    if systemctl is-active -q sharedbox-web; then
        say "done. Dashboard: http://${IP:-<tailscale-ip>}:${PORT:-8090}/  Join: http://$(hostname):${PORT:-8090}/join"
    else
        warn "sharedbox-web is not running yet. Check: journalctl -u sharedbox-web"
    fi
    # push the new agent rules into every account now, not at the next 6-hourly janitor run
    systemctl start --no-block sharedbox-janitor.service || true
    # serve every T3 over https on the Tailscale name (pairing and machine-to-machine links need it)
    sharedbox-janitor t3-https || true
    say "refreshing every user's agent rules (janitor run started)"
    say "next: share this machine with friends in the Tailscale admin console, then send them the text from:"
    say "  box invite --note \"<who>\""
fi
if [[ $PUBLIC_MODE != cloudflare || -z $PUBLIC_URL ]]; then
    say "optional public access: set up Cloudflare Tunnel + Access:"
    say "  sudo bash $SHARE/cloudflare-setup.sh"
elif [[ $APPLY == 1 ]]; then
    say "public invites: box invite --email friend@example.com (check: sudo sharedbox-admin cloudflare status)"
fi
if [[ $(conf_get TUNE_CPU_MITIGATIONS) != off ]] && grep -qs '^Mitigation' /sys/devices/system/cpu/vulnerabilities/{meltdown,mds,mmio_stale_data,retbleed}; then
    say "speed option: this CPU pays ~5-15% on git, npm and test runs for its side-channel protections. On a machine"
    say "  shared only with people you trust, set TUNE_CPU_MITIGATIONS=off in ${ETC}/sharedbox.conf and re-run (applies at the next restart)."
fi
if [[ $APPLY == 1 && ! -e $STATE/install-counted ]]; then
    count_install install && touch "$STATE/install-counted"
fi
[[ $APPLY == 1 ]] || say "dry run only. Re-run with --apply to install."
