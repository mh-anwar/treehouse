#!/bin/bash
# dockerd-rootless.sh, what an account's own Docker starts (nix/parts/devbox.nix): nixpkgs' script, with this
# account's containers together in one group with a memory limit (DOCKER_MEMORY_MAX), so they can't push its agents and
# T3 out of memory. An account that chose a group of its own, or its own config file, keeps it.
REAL=@real@
own="$*$(cat "${XDG_CONFIG_HOME:-$HOME/.config}/docker/daemon.json" 2>/dev/null)"
case "$own" in *cgroup-parent*|*--config-file*) exec "$REAL" "$@" ;; esac
max=$(python3 -I -c 'import sys; sys.path.insert(0, "/usr/lib/sharedbox"); import sbcommon as s; print(s.docker_memory_max(s.load_config(), account=True) or "infinity")' 2>/dev/null)
# no containers are up now: Docker is only starting
[ -n "$max" ] && systemctl --user set-property --runtime containers.slice MemoryMax="$max" && exec "$REAL" --cgroup-parent=containers.slice "$@"
exec "$REAL" "$@"
