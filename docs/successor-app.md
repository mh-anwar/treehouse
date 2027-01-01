# Registering an application for takeover

[Successor](successor.md) can manage one application in place of the built-in
site. Treehouse manages the main permit, systemd, transfer and retention. The
application owns its data format, consistency, installation and member reports.
The default manifest is null. Fresh installs, joins and upgrades do not opt in.

## Operator steps

1. Install the application and the same Treehouse release on both linked
   machines. Match the enrolled accounts, numeric UIDs, application IDs and
   versions. Prepare the same public URL, tunnel, Access policy and account
   bindings. Leave the standby connector stopped. The application must use
   system services under system.slice and honor the gate on every writer.
2. Import `nix/successor-app.nix` and the application module. Set
   `services.successor-app.manifest` to the application's manifest on both
   machines. Enable OpenSSH over their existing private link. Keep the
   adjustable primary and secondary roles. Rebuild during maintenance because
   the guard takes over startup of the registered units. Confirm the standby
   has no open member sockets. Update both manifests when membership changes.
3. With an already registered, compatible referee and trusted key, enable
   `box successor watch` on the main. Confirm watch with `box successor` on
   both. The signed roster exchange provisions a separate key for each member
   and host. Allow two sync cycles for discovery. No personal SSH changes are
   needed. Watch sends signed observations and private copies. It never changes
   roles. Review `box successor test` on the standby and the journal of
   `sharedbox-app-refresh` for several days. Automatic takeover being off
   during watch is expected.
4. Keep watching until the owner approves activation. Use `box successor on`
   first on the main and then on the standby. Expect a short service restart.
   At least one fresh verified copy is required to arm a standby. Check all
   members first. After a move, wait for reverse copies on the returned
   machine and re-arm it there. This permits a later move back. It does not
   force a switch. Never remove the guard from an armed machine.

### Costs and limits

The timer checks every two minutes. A copy is due 12 minutes after capture,
independent of machine backups. For payloads of at least 4 GiB, the interval
becomes 24 minutes if the previous source or current receiver reports full
I/O pressure of at least 25 percent. This assumes a single transfer normally
finishes in a few minutes. These are scheduling targets. Accounts run serially
with a three-minute deadline each. After 30 minutes a verified copy counts as
old. It still restores at takeover with a warning. No verified copy leaves
that member closed. A lost referee can leave the site unavailable.

Allow two full payloads per account and source generation, plus the app's
installed and preserved homes. Each changed snapshot is read, checked and
hashed. Only changed 1 MiB blocks cross SSH. The inactive file can lag by two
revisions, so the receiver compares each actual block before writing. It
rechecks the complete digest and asks the app to validate before switching.
The current file remains usable after interruption. Older generations and
preserved homes require operator review. Budget for referee requests, disk
reads, storage and network traffic according to the existing plans.

The private key stays with the member. Its public key travels in signed
rosters, separate from login keys. The receiver pins the peer host key and
disables agents and other identities. The sender restricts the key to that
peer IP and a forced sender command for the matching account and app.
A trusted enrolled peer can receive **everything the application exports**,
including service identity material. Consider the standby equally sensitive.
A stale snapshot can predate access revocation. Keep access controls outside
the restored data current.

## Manifest version 1

The Nix module writes `/etc/treehouse/successor-app.json`. Supply an ID, shared
units, per-member units, and absolute argv arrays. For example a service
without socket activation can put its service directly in `start`.

```json
{
  "version": 1,
  "id": "notes",
  "shared": ["notes-gateway.service"],
  "members": {
    "ada": {
      "start": ["notes-ada.socket"],
      "onDemand": ["notes-ada.service"]
    }
  },
  "commands": {
    "copy": ["/opt/notes/adapter", "copy"],
    "check": ["/opt/notes/adapter", "check"],
    "install": ["/opt/notes/adapter", "install"],
    "returned": ["/opt/notes/adapter", "returned"],
    "report": ["/opt/notes/adapter", "report"],
    "restore": ["/opt/notes/adapter", "restore"]
  }
}
```

Commands run as the member without a shell. They read one JSON object from
stdin. Exit nonzero on failure. Except for copy, return a JSON object with
`ok: true`. Do not write logs to stdout.

| Command | Input and response |
| --- | --- |
| copy | Receives the previous opaque `state` or null. Emit a JSON line with `size`, optional `extra` byte count, `metadata` and next `state`, then exactly the extra bytes and the consistent payload. Limits are 4 MiB header, 1 MiB extra and 64 GiB payload. Only when identity proves no change may the app emit `same: true` with state and metadata and no bytes. |
| check | Receives `directory` containing `payload` and `extra`, and `previous` or null. Verify both and continuity without changing either payload. |
| install | Receives `directory`, `source`, `epoch`, `capture` (Unix seconds), `freshSeconds` and `metadata`. Preserve any old home. This may run again after a restart, so return success for the same installed generation without replacing new work. |
| returned | Receives new `source` and oldest successful `capture` or zero. Preserve and report potentially newer local work. |
| report | Receives `key` or null. Return a personal report with a plain `message` for `box successor`. The JSON result is in `application`. A keyed `box successor recovery ID --json` returns the response directly. |
| restore | Optional explicit `box successor restore ID --json` action. Resolve the key against trusted saved metadata. Never execute a command supplied by the client. |
