#!/bin/sh
# treehouse recovery SSH: the forced command for every recovery login (authorized_keys command=). Plain sh on
# purpose: it must work when Python or treehouse itself is what's broken. It writes the journal and the event log,
# leaves a note, starts the owner account's alert in the background (heal sends it later if Python can't), then runs what
# was asked, or a shell. What was asked is never recorded: it may carry a secret.
who=$(printf '%s' "${1:-unknown}" | tr -cd 'a-z0-9-' | cut -c1-31)
from=$(printf '%s' "${SSH_CLIENT%% *}" | tr -cd '0-9a-fA-F.:%a-z' | cut -c1-64)
what=shell
[ -n "$SSH_ORIGINAL_COMMAND" ] && what=command
ts=$(date +%s)
logger -t sharedbox-recovery -p auth.warning "recovery login from ${who} (${from}): ${what}" 2>/dev/null
printf '{"ts": %s, "kind": "recovery_login", "user": null, "by": "%s", "from": "%s", "cmd": "%s"}\n' \
    "$ts" "$who" "$from" "$what" >> /var/lib/sharedbox/events.jsonl 2>/dev/null
d=/var/lib/sharedbox/recovery/logins
mkdir -p -m 0700 "$d" 2>/dev/null
note="$d/$ts-$$.json"
( umask 077; printf '{"ts": %s, "by": "%s", "from": "%s", "cmd": "%s"}\n' "$ts" "$who" "$from" "$what" > "$note" ) 2>/dev/null
if command -v setsid > /dev/null 2>&1; then
    setsid /usr/lib/sharedbox/sharedbox-recovery login-alert "$note" < /dev/null > /dev/null 2>&1 &
fi
if [ -n "$SSH_ORIGINAL_COMMAND" ]; then
    exec /bin/bash -c "$SSH_ORIGINAL_COMMAND"
fi
exec /bin/bash -l
