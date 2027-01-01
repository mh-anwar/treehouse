#!/usr/bin/env bash
# treehouse's installer on NixOS. Safe to re-run (idempotent).
#
#   install.sh --apply --state-only   the state treehouse keeps outside the NixOS configuration: config file, folders,
#                                     keys, which units a setting turns on, agent launchers and rules. The module runs it
#                                     at boot and after every switch (treehouse-setup.service, docs/nixos.md section 4)
#   install.sh --state-only           the same as a dry run: print what would happen, change nothing
#   install.sh --code-to DIR          copy treehouse's code to DIR/lib/sharedbox and DIR/share/sharedbox (nix/package.nix)
#   options for --state-only:
#     --admins alice,bob              the owner accounts, when the config file is created
#     --tools full|minimal            TOOLS_PROFILE
#     --mail-to you@gmail.com         where health reports and alerts go
#     --take-over-public-site         run the public site here though another machine runs it
#
# Files, units and packages come from the package and the module (nix/). This script never touches sshd,
# tailscaled, the firewall or the network, and never reboots.
set -euo pipefail
# install.sh runs the checkout's Python helpers as root: never leave root-owned __pycache__ folders in
# the (account-owned) checkout, which would block that account's own git and Python later
export PYTHONDONTWRITEBYTECODE=1

APPLY=0
ADMINS=""
CODE_TO=""
STATE_ONLY=0
PROFILE=""
MAIL_TO=""
TAKE_OVER=()   # --take-over-public-site: start the tunnel connector here even though another machine runs it
while [[ $# -gt 0 ]]; do
    case $1 in
        --apply) APPLY=1 ;;
        --admins) ADMINS=$2; shift ;;
        --state-only) STATE_ONLY=1 ;;
        --no-tools) ;;   # accepted for older callers: the tools have their own unit (treehouse-tools-first)
        --code-to) CODE_TO=$2; shift ;;
        --tools) PROFILE=$2; shift
                 [[ $PROFILE == full || $PROFILE == minimal ]] || { echo "--tools: full or minimal" >&2; exit 2; } ;;
        --mail-to) MAIL_TO=$2; shift ;;
        --take-over-public-site) TAKE_OVER=(--take-over) ;;
        -h|--help) sed -n '2,17p' "$0"; exit 0 ;;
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

# treehouse's code: lib/ and bin/ into LIB, share/ into SHARE.
install_code() {
    do_ install -d -m 755 "$LIB" "$SHARE"
    # every module in lib/ (a list here once missed a new one, and `box` failed on import)
    for f in "$SRC"/lib/sb*.py "$SRC"/lib/sb*.mjs; do do_ install -m 644 "$f" "$LIB/$(basename "$f")"; done
    for f in box sharedbox-admin sharedbox-janitor sharedbox-web sharedbox-tools sharedbox-health sharedbox-update \
             treehouse-screen sharedbox-gate sharedbox-tune sharedbox-backup sharedbox-checkq sharedbox-checkq-release sharedbox-recovery \
             sharedbox-netguard sharedbox-wifi-guard; do
        do_ install -m 755 "$SRC/lib/$f" "$LIB/$f"
    done
    # machine successor daemon and standalone witness (docs/successor.md; off by default)
    do_ install -m 755 "$SRC/lib/sharedbox-successor" "$LIB/sharedbox-successor"
    do_ install -m 755 "$SRC/lib/sharedbox-witness" "$LIB/sharedbox-witness"
    # Optional subscription proxy. Package source only, never a local policy or credentials.
    do_ install -d -m 755 "$SHARE/pool"
    do_ install -m 644 "$SRC/share/pool/"{go.mod,main.go,main_test.go} "$SHARE/pool/"
    do_ install -d -m 755 "$SHARE/witness"
    do_ install -m 644 "$SRC/share/witness/worker.js" "$SHARE/witness/worker.js"
    # shell helpers (bin/: not Python, so they stay out of lib/'s lint and compile checks)
    for f in sharedbox-docker sharedbox-heavy sharedbox-agent-guard sharedbox-route-shim sharedbox-ssh-share sharedbox-stop-note; do
        do_ install -m 755 "$SRC/bin/$f" "$LIB/$f"
    done
    do_ install -m 755 "$SRC/lib/sharedbox-heavy-run" "$LIB/sharedbox-heavy-run"   # Python, so it lives in lib/
    # checks that move by themselves (lib/sbroute.py): the programs agents start them with
    do_ install -m 755 "$SRC/lib/sharedbox-route" "$LIB/sharedbox-route"
    # test browsers that move (lib/sbbrowser.py): off unless ROUTE_CHECKS has "browser" in it
    do_ install -m 755 "$SRC/lib/sharedbox-browser" "$LIB/sharedbox-browser"
    do_ install -m 644 "$SRC/lib/browser-hook.cjs" "$LIB/browser-hook.cjs"
    do_ install -d -m 755 "$LIB/route-bin"
    for f in npm npx pnpm bun cargo go python3 uv nix; do do_ ln -sfn ../sharedbox-route-shim "$LIB/route-bin/$f"; done
    do_ install -m 755 "$SRC/lib/sharedbox-cmd-guard" "$LIB/sharedbox-cmd-guard"  # Python, so it lives in lib/
    do_ install -m 755 "$SRC/lib/sharedbox-fresh-copy" "$LIB/sharedbox-fresh-copy"  # git's hook: nix/parts/core.nix
    do_ install -m 755 "$SRC/lib/sharedbox-nix-hook" "$LIB/sharedbox-nix-hook"    # NixOS: nix/parts/builders.nix
    do_ install -m 644 "$SRC/share/AGENTS.md" "$SHARE/AGENTS.md"
    do_ install -m 644 "$SRC/share/HELP.md" "$SHARE/HELP.md"
    do_ install -m 644 "$SRC/share/update-floor" "$SHARE/update-floor"   # sharedbox-update: how far back a machine may go
    # remote recovery (docs/recovery.md): what another machine's login over recovery SSH runs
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
        "$SRC/share/crash-review/T3-LINKS.md" "$SRC/share/crash-review/PROBLEMS.md" "$SHARE/crash-review/"
    # what each release changed, and the steps an update needs from somebody (lib/sbnews.py)
    for d in whatsnew update-steps; do
        do_ rm -rf "$SHARE/$d"
        do_ cp -r "$SRC/share/$d" "$SHARE/$d"
        do_ chmod -R u=rwX,go=rX "$SHARE/$d"
    done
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
# Nothing has changed yet.
if [[ $(. /etc/os-release && echo "$ID") != nixos ]]; then
    echo "treehouse runs on NixOS only; nothing was changed (docs/nixos.md, section 7, moves a machine that has it already)" >&2
    exit 3
fi
if [[ $STATE_ONLY == 0 ]]; then
    echo "On NixOS treehouse is a NixOS module, not installed with this script: see docs/nixos.md" >&2
    echo "(sudo nix run github:mh-anwar/treehouse#setup)" >&2
    exit 1
fi
# treehouse's own units (lib/sbunits.py): /etc/systemd/system is generated and read-only on NixOS, so units written at
# runtime live in /etc/systemd/system.attached, and "enabled" = a Wants= drop-in on the unit's [Install] targets.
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
# sshd: never modified here, only checked
systemctl is-active -q sshd.service sshd.socket 2>/dev/null \
    || warn "sshd is not running, so friends can't log in. Turn it on in the NixOS configuration (services.openssh.enable)"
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

# ---------- config ----------
say "files: from the NixOS package (state only)"
do_ install -d -m 755 "$ETC"
if [[ ! -e $ETC/sharedbox.conf ]]; then
    do_ install -m 644 "$SRC/etc/sharedbox.conf" "$ETC/sharedbox.conf"
    if [[ -n $ADMINS ]]; then do_ sed -i "s/^ADMIN_USERS=.*/ADMIN_USERS=$ADMINS/" "$ETC/sharedbox.conf"; fi
else
    say "keeping existing $ETC/sharedbox.conf (new settings use built-in defaults; see $SRC/etc/sharedbox.conf)"
    # one written before the first start names no owner, and then nobody could use the owner commands
    if [[ -n $ADMINS && -z $(conf_get ADMIN_USERS) ]]; then
        do_ sed -i '/^ADMIN_USERS=/d' "$ETC/sharedbox.conf"; do_ sh -c "echo 'ADMIN_USERS=$ADMINS' >> '$ETC/sharedbox.conf'"
    fi
fi
if [[ -n $PROFILE ]]; then
    if grep -q '^TOOLS_PROFILE=' "$ETC/sharedbox.conf" 2>/dev/null; then
        do_ sed -i "s/^TOOLS_PROFILE=.*/TOOLS_PROFILE=$PROFILE/" "$ETC/sharedbox.conf"
    else do_ sh -c "echo 'TOOLS_PROFILE=$PROFILE' >> '$ETC/sharedbox.conf'"; fi
fi
if [[ -n $MAIL_TO ]]; then
    if grep -q '^MAIL_TO=' "$ETC/sharedbox.conf" 2>/dev/null; then do_ sed -i "s/^MAIL_TO=.*/MAIL_TO=$MAIL_TO/" "$ETC/sharedbox.conf"
    else do_ sh -c "printf '\\n# health email (see sharedbox-health)\\nMAIL_TO=%s\\n' '$MAIL_TO' >> $ETC/sharedbox.conf"; fi
fi
# settings fixed by the NixOS configuration: a marked block at the end of sharedbox.conf, so every reader
# (Python, the shell helpers, this script) sees them and the last one wins (lib/sbcommon.py write_nix_block)
do_ env SHAREDBOX_CONF="$ETC/sharedbox.conf" python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import sbcommon; sbcommon.write_nix_block()' "$SRC/lib"
# every team: repo.git immutable (a sticky folder where the filesystem can't), its top root's with only what a bare
# repo holds (a member could otherwise run code as teammates who push); a repo.git a member put there goes to the
# trash and an empty locked one replaces it
do_ env SHAREDBOX_LIB="$LIB" python3 -I -c 'import os, sys; sys.path.insert(0, os.environ["SHAREDBOX_LIB"]); import sbteam; sbteam.lock_all_repos()' \
    || warn "could not lock down the team repositories' hooks"
do_ install -d -m 755 /usr/local/bin /usr/local/sbin
do_ ln -sfn "$LIB/box" /usr/local/bin/box
do_ ln -sfn "$LIB/sharedbox-admin" /usr/local/sbin/sharedbox-admin
do_ ln -sfn "$LIB/sharedbox-janitor" /usr/local/sbin/sharedbox-janitor
do_ ln -sfn "$LIB/sharedbox-tools" /usr/local/sbin/sharedbox-tools
do_ ln -sfn "$LIB/sharedbox-health" /usr/local/sbin/sharedbox-health
do_ ln -sfn "$LIB/sharedbox-recovery" /usr/local/sbin/sharedbox-recovery
do_ ln -sfn "$LIB/sharedbox-tune" /usr/local/sbin/sharedbox-tune
do_ ln -sfn "$LIB/sharedbox-netguard" /usr/local/sbin/sharedbox-netguard
do_ ln -sfn "$LIB/sharedbox-backup" /usr/local/sbin/sharedbox-backup
do_ ln -sfn "$LIB/sharedbox-successor" /usr/local/sbin/sharedbox-successor
do_ ln -sfn "$LIB/sharedbox-witness" /usr/local/sbin/sharedbox-witness

say "state directory"
do_ install -d -m 755 "$STATE"
do_ install -d -m 700 -o sharedbox -g sharedbox "$STATE/spool"
do_ install -d -m 1753 -g sharedbox "$STATE/requests"   # anyone may drop a request; only root/dashboard can list
[[ -e $STATE/users.json ]] || do_ sh -c "echo '{\"users\": {}}' > $STATE/users.json"
[[ -e $STATE/events.jsonl ]] || do_ install -m 644 /dev/null "$STATE/events.jsonl"
do_ install -d -m 755 "$STATE/health"
do_ install -d -m 755 "$STATE/skills"   # skills admins publish with `box skills share`
do_ install -d -m 700 "$STATE/audit"
# public front door: signup invite records, written only by root, readable by sharedbox-gate/-web
do_ install -d -m 750 -g sharedbox "$STATE/gate" "$STATE/gate/invites"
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

# ---------- agents ----------
command -v setfacl >/dev/null || warn "setfacl not found (package acl): files friends add to shared servers may not be group-writable"
# Retired per-user agent pins (`box updates manual`): request records and notices move from $STATE/agent-pins to
# $STATE/user-state, and every agent launcher is rewritten to follow <pkg>/current. Idempotent; also runs with
# the nightly sharedbox-tools update. Also /etc/t3code/policy.json (T3_CHANNEL).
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
do_ install -d -m 755 "$UNIT_DIR"
do_ systemctl daemon-reload
# equal limits for every account, the owner account included (guaranteed RAM, no CPU cap, equal weight), and shared servers:
# slice limits, folder owners, SHARED_GROUP = friends + admins (never starts/stops a server)
do_ "$LIB/sharedbox-admin" reapply >/dev/null
sb_enable --now sharedbox-provision.path sharedbox-requests.path sharedbox-janitor.timer \
    sharedbox-tools-update.timer sharedbox-tick.timer sharedbox-sweep.timer sharedbox-drives.timer
# check queue: test runs, type checks, lints and builds take turns (CHECK_SLOTS). A restart continues anything it
# had paused, then picks up the new code.
sb_enable sharedbox-checkq.service
do_ systemctl restart sharedbox-checkq.service || warn "the check queue didn't start (journalctl -u sharedbox-checkq)"
# federation (same accounts on every box in BOXES): a signing key once, then a 5-minute timer that does nothing
# until another box is trusted (sharedbox-admin fed-trust; docs/multibox.md)
do_ "$LIB/sharedbox-admin" fed-init
# nightly self-update (sharedbox-update --auto); AUTO_UPDATE=0 keeps the button only
if [[ $(conf_get AUTO_UPDATE) =~ ^(0|no|off|false)$ ]]; then
    sb_disable --now sharedbox-autoupdate.timer 2>/dev/null || true
else
    sb_enable --now sharedbox-autoupdate.timer
fi
sb_enable --now sharedbox-fed.timer
# a new machine that carries a code from the main one joins the others by itself (does nothing without the code's file)
sb_enable --now sharedbox-join.path
# backups (sharedbox-backup): every BACKUP_EVERY_HOURS once BACKUP_DIR is set, or while BACKUP_AUTO=on looks for a place. A hand-made
# restic setup in /etc/treehouse-backup is taken over first (same repository and password; its timer and script go).
do_ "$LIB/sharedbox-backup" adopt || warn "the hand-made backup wasn't taken over (see sharedbox-backup adopt)"
if [[ -n $(conf_get BACKUP_DIR) || -n $(conf_get BACKUP_SERVE_DIR) ]] && ! command -v restic >/dev/null; then
    warn "add restic to the NixOS configuration: backups can't run without it"
fi
if [[ -n $(conf_get BACKUP_DIR) || $(conf_get BACKUP_AUTO) =~ ^(on|1|yes|true)$ ]]; then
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
# network self-recovery: net-guard checks the network every 30 s and fixes it step by step (links,
# Wi-Fi supplicant, networkd + tailscaled, a USB re-plug of a wedged dongle; a reboot only after 20 min with no
# working link, at most every 6 h, never during a system switch). NET_GUARD=0 turns it off.
if [[ $(conf_get NET_GUARD) =~ ^(0|no|off|false)$ ]]; then
    sb_disable --now sharedbox-netguard.timer 2>/dev/null || true
else
    sb_enable --now sharedbox-netguard.timer
fi
# every boot, and right now: the runtime half of machine tuning (the rest is NixOS options in the module)
sb_enable sharedbox-tune.service
do_ "$LIB/sharedbox-tune" apply || warn "box tuning (sharedbox-tune apply) didn't fully apply; see \`box tune\`"
# Remote recovery (docs/recovery.md): the other machines can bring this one back when RECOVERY_SSH=on. RECOVERY=off
# removes it. Never reboots.
do_ "$LIB/sharedbox-recovery" setup || warn "remote recovery didn't fully set up (sudo sharedbox-recovery status)"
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
# the owner sign-in on the public site opens their own T3 only when its port is set here (it's easy to leave
# behind when the public site moves to another machine with the main role)
if [[ -n $PUBLIC_URL && $PUBLIC_MODE == cloudflare && -n $(conf_get CF_OWNER_EMAILS) && -z $(conf_get OWNER_T3_PORT) ]]; then
    warn "public site: the owner T3 port isn't set, so the owner sign-in can't open their T3 there; set OWNER_T3_PORT (usually 3773) in $ETC/sharedbox.conf and run the installer again"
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
# A report or alert without email set up goes to the owner account's inbox (or the log) and exits 0, so a box without
# MAIL_TO no longer ends up with a failed unit: clear one left from before, and turn the weekly timer back on where it
# was switched off by hand because of that failure (enable --now is what re-enables it on every install/update).
do_ systemctl reset-failed sharedbox-health-report.service sharedbox-health-check.service 2>/dev/null || true
sb_enable --now sharedbox-health-sample.timer sharedbox-health-check.timer sharedbox-health-report.timer
do_ systemctl restart sharedbox-health-report.timer
command -v smartctl >/dev/null \
    || warn "smartmontools not installed; add it to the NixOS configuration (services.smartd)"
if [[ ! -s $(conf_get SMTP_PASSWORD_FILE || true) && ! -s $ETC/smtp-password ]]; then
    warn "email not set up yet: set MAIL_TO in $ETC/sharedbox.conf (or --mail-to), then store a Gmail app password"
    warn "in $ETC/smtp-password the way INSTALL.md step 4 says (a script the owner runs; never pasted into a terminal),"
    warn "then test: sudo sharedbox-health test-email"
fi
say "updates: NixOS updates come from the machine's configuration; treehouse adds no update timers"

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
if grep -qs '^Mitigation' /sys/devices/system/cpu/vulnerabilities/{meltdown,mds,mmio_stale_data,retbleed}; then
    say "speed option: this CPU pays ~5-15% on git, npm and test runs for its side-channel protections. On a machine"
    say "  shared only with people you trust, set services.treehouse.machine.cpuMitigations = false in /etc/nixos and switch (applies at the next restart)."
fi
if [[ $APPLY == 1 && ! -e $STATE/install-counted ]]; then
    count_install install && touch "$STATE/install-counted"
fi
[[ $APPLY == 1 ]] || say "dry run only. Re-run with --apply to install."
