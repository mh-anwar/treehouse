#!/bin/sh
# Forced command for recovery logins in the initramfs: note the session (the deadline waits while one is open),
# say who came in on the console and in the kernel log, then run what was asked (or a shell).
who="${1:-unknown}"
mkdir -p /run/treehouse-rescue-sessions
touch "/run/treehouse-rescue-sessions/$$"
trap 'rm -f "/run/treehouse-rescue-sessions/$$"' EXIT
echo "<4>treehouse: recovery login from ${who} (${SSH_CLIENT%% *})" > /dev/kmsg 2> /dev/null
if [ -n "$SSH_ORIGINAL_COMMAND" ]; then
    /bin/bash -c "$SSH_ORIGINAL_COMMAND"
else
    cat /etc/motd 2> /dev/null
    /bin/bash -l
fi
