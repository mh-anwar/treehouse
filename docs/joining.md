# Adding and removing a machine

A new machine links with every other one by itself: `box machines add cedarbox` on the main machine (or Machines, "Add a
machine" on the dashboard) gives a code; the new machine gets it from the person at the installer, from the stick, or from
an agent, and does the rest. `box machines remove cedarbox` undoes all of it everywhere. Code: `lib/sbjoin.py` (protocol and
list, pure), `lib/sbadminjoin.py` (root). Tests: `tests/test_join.py`, `nix/tests/joining.nix`.

The list of machines is also the list of whom a machine trusts. Root on a listed machine can add keys to friends' accounts on the
others, turn them off, and hold their backups (docs/multibox.md, "Risks and limits"). So who gets into the list is what this
page is about.

## The flow

1. **A code.** The main machine makes it for one planned name. It works once, for 4 hours (`--hours`, at most 72), and can be
   cancelled. It is shown once; the machine keeps only a verifier (below).
2. **A check, before anything is erased.** The installer, signed in to Tailscale, asks the main machine whether it takes the
   code. That uses nothing up. It keeps the code alive for at least 3 more hours, because an installation takes a while, but
   never past 24 hours after it was made (or past its own end, when that is later).
3. **Joining**, at the first start: `sharedbox-join.service` finds the code in `/etc/sharedbox/fed/join.json` (root, 0600), sends
   this machine's roster key and SSH host key with a proof, and gets back every machine's address and key with the main
   machine's proof. It trusts those keys, becomes a secondary, and deletes the code. Until then it tries again by itself, every 15
   seconds to 2 minutes, over restarts, for up to 72 hours. Only an answer proven by the main machine ends it earlier.
4. **The others.** The main machine's signed roster has a `list`: name, address, key and `at` (when it joined) of every machine, and
   `removed`: fingerprints of keys that are out. It asks each machine to sync now (`sync`, a signed request); each takes the changes
   over, pins the new key, and links. A machine that is off does so when it is back.
5. **What is missing.** Every roster also says whose keys that machine trusts and when it last read each one's roster (`links`),
   whom it takes the list from, and which shared settings differ. From that the main machine works out what is missing between the
   new machine and each other one, in both directions. `box machines joining cedarbox --follow` says each step and ends with exit code 0 only when
   nothing is missing. 3: it joined, but something is missing, and the output names it. 1: it didn't join. The dashboard shows the
   same.

`box machines check` runs step 5 for any machine at any time. Everything has `--json`.

### What a new machine gets

Friends' accounts, shared settings, keys, T3 links, Nix builders and wake addresses come through the federation that was there
already (docs/multibox.md). New is the owner account's SSH: the machines from before can sign in on the new one as the owner account (its T3 links and agent
balancing need that). The other direction is off unless it was asked for (`--owner-ssh`, a checkbox on the dashboard, later
`box machines owner-ssh cedarbox on`), because on most installs that account is root. Between two machines that were linked before,
nothing changes.

### Removing

On the main machine: out of `BOXES`, its key out of `allowed_signers`, the key's fingerprint into `removed`. The others do the same
from the signed list. On each machine every account loses the removed machine's keys, SSH names and T3 links, T3 sessions which
that machine opened there are ended, and its backups are no longer accepted (the ones it sent are kept, its password is replaced).
Accounts that were copied *from* it are suspended, unless they are the main machine's own friends. What can't be done at once (T3 doesn't
answer) is written down with the machine's key and tried at every sync for a week, also when a new machine has its name by then. The
removed machine is told, when it is on, and then stands alone: no list, no trusted keys, its own main machine. Its accounts and files stay.

A list edited by hand (`box friends boxes`) does none of this: the machine is no longer asked or listened to, as before.

The result names what removing can't take back: the Tailscale device, sign-ins copied to it (GitHub, Claude), what someone who controlled it
left in friends' accounts elsewhere while it was linked (root there can sign in as them), the Successor rule's referee, backups others keep
there, and keys someone wrote by hand into the owner account's `authorized_keys`. Those are named, never deleted: the removed machine is the
one that says which keys are its own, and it could name the owner account's laptop.

A machine that was set up again (new drive) has a new key: `box machines add cedarbox --replace`. The old key goes to `removed` when
the new machine joins. The code is bound to the existing address and trusted key. If either changes before use,
check which machine now owns that name and issue a new code. Replacement codes issued before this check was
introduced need to be issued again. An ordinary code for a new machine cannot overwrite an existing key.

### Interrupted

Each change is written down before it is made and can be repeated (`joins_settle`, `join_take`). The tests stop the machines before
every single lasting change, in a join and in a removal; afterwards the next sync finishes it. To undo a join: `box machines cancel`
while the code is unused, `box machines remove` afterwards.

## Whom a machine follows

Each secondary remembers the main machine it follows (`main` in `fed/machines.json`, from the code's answer, or from the first sync after
the update). Accounts, shared settings, the referee and the list all come from that one (`sbjoin.main_of`):

- While it says it is the main machine, others who say so too change nothing; that is logged and shown.
- Another one is followed only when the remembered one's own signed roster says it handed the role over.
- When the old main machine is gone for good and can't say so: `box machines follow NEWMAIN` on each machine.
- The main machine follows nobody. `unlinked`, the request that makes a machine stand alone, counts only from the machine it follows.

## The proof

SCRAM (RFC 5802) with scrypt, over one round trip. A code is 25 characters: the main machine's Tailscale address, 95 random
bits, and a check character for typing mistakes.

- `dk = scrypt(code, salt = planned name)`, `client = HMAC(dk, "client")`, `server = HMAC(dk, "server")`. The main machine keeps
  `H(client)` and `server`.
- Request: a document (operation, name, its own address, the main machine's address, a nonce, its keys) and `client XOR HMAC(H(client),
  document)`. To join, it is also signed with the key it registers.
- Answer: a document and `HMAC(server, H(request) + document)`, signed with the main machine's roster key, which is in the document.

Why not something simpler: a bearer token would be readable by whoever answers at that address, and a stored hash that is itself the
shared key would let anyone who reads a backup of the main machine join. Why no PAKE: with 95 random bits there is nothing to guess
offline, and it needs no cryptography that Python's standard library doesn't have.

## What could go wrong

"Tailnet" is anyone whose device is in the same Tailscale network. Each row has a test in `tests/test_join.py` (class `Attacks` unless named).

| Who, with what | What happens |
|---|---|
| A tailnet device that takes the planned name or address | Nothing: without the code's proof every request gets the same "not accepted". `/api/peer/join` is a 404 unless a code was made in the last days: it goes on answering for a while after a code was used, so a second computer with the same code is noticed. |
| Guessing codes, or keeping the door busy | 95 bits. 60 requests in 10 minutes and one at a time per address, 3 at once in all reach root, and only complete ones (10 seconds for the body). Wrong tries are counted and shown. They don't end the code: then anyone could stop a join. |
| Asking which names are expected | An unknown name and a wrong code get the same answer. |
| A recorded request, sent again | The address in it must be the sender's, so it fails from anywhere else. From the same address it changes nothing. |
| A request changed on the way | The proof covers every byte, and the signature the key. |
| Someone who answers in the main machine's place | They can't make the answer's proof. The new machine believes nothing, changes nothing and keeps trying; what they saw doesn't help them. |
| Someone who reads the main machine's files or a backup | They find the verifier: not enough to join. With it they could answer a new machine in the main one's place while that code is open; the file is root only. |
| **A stolen stick or code** | Whoever proves it first joins, under the planned name. This is the real risk, so: it works once, for hours, and is visible while open; the owner account is told when a machine joined; when a second computer proves the same code, it is refused and the owner account is told at once, with both addresses (for as long as any machine could still be trying it: 6 days). `box machines remove` then puts the first one out everywhere. A stick with a code also holds a Tailscale key, so make both short-lived. |
| Two computers at the same moment | One lock: exactly one gets in. |
| A friend's account on a linked machine | It can't make codes (the owner account only, checked by root from the request file's owner), and a request from a linked machine's address, or the main machine's own, is refused even with the code. |
| A new machine that registers someone else's key | The request must be signed with that key, and keys already in use are refused. |
| **A new machine that turns bad** | It is a member, with what members can do. It can't bring in others, add accounts, change settings, dissolve the group or stop its own removal by calling itself the main machine, also when the real one has been off for days ("Whom a machine follows"). A roster of the wrong shape is ignored as a whole. Its used code changes nothing any more. It gets no owner-account sign-in elsewhere unless that was chosen. |
| A renamed machine, or one with another name than planned | Names in the list belong to keys and addresses, not to host names, so renaming a linked one changes nothing. A code only works for its planned name. |
| The main role moves during a join | The hand-over is refused while a code is open or the new main machine doesn't know the new one yet. If it moves anyway, the old main machine says no for good and the new machine stops. |
| The main machine is gone for good | The others keep their list and take no changes until the owner account says on each: `box machines follow NEWMAIN`. |
| A list that names one address or key twice, or a key for a known name | Neither duplicate counts. A trusted key is never replaced; only a removal of that very key makes room for a new one (`TheList`). |
| A removed machine that comes back | Its key is trusted nowhere, its address reads nothing, and the list keeps the key's fingerprint out (`Removing`). |

**Not covered.** Root on the main machine decides about everything. Someone who has the code *and* is quicker than the real machine is in
until they are removed, and may have copied what members get: friends' accounts and their GitHub and Claude sign-ins. A machine
linked by hand (`box friends boxes`) is still trusted on first contact, as before; a machine that joined with a code never trusts
that way. The list has at most 32 machines and remembers 64 removed keys.

## Upgrades and mixed versions

The new roster fields are ignored by older versions, and a roster without them changes nothing. Machines linked by hand have `at: 0` in the
list, and only a machine that joined with a code takes those over: existing groups keep exactly the list they have, also where two
machines' lists differ. One thing is stricter for them too: after the first sync, a secondary no longer follows another main machine on that
machine's word alone. A planned hand-over isn't affected; when the old main machine is turned off for good before the others heard
from it, they wait for it or for `box machines follow`. A secondary that hasn't been updated can't take a new machine over by itself; it shows up as missing, with
what to do, and catches up after its update. The code needs the new version on the main machine and on the new one.
`treehouse-setup --join NAME` and `box friends boxes` work as before.

## Rehearse a release on an isolated group

The `vm-installer-join` Nix check starts two linked machines and gives a fresh guest one invitation before its first setup. It exercises the installer's settings and join file handoff. The guests use an isolated LAN with simulated Tailscale addresses. Real SSH, the join services, user synchronization and the secondary role are checked before and after a restart. The disk installer has its own separate UEFI test.

For a change to the Treehouse package, the same check can switch the joined machine to the candidate NixOS system and back. Supply clean trusted source exports in sibling directories named `prior` and `candidate`. Use versions with compatible NixOS modules, the same nixpkgs pin and the same package layout. The candidate module is used for both closures. Save this expression beside those directories as `test.nix`.

```nix
let
  self = builtins.getFlake (toString ./candidate);
  pkgs = self.inputs.nixpkgs.legacyPackages.x86_64-linux;
in import ./candidate/nix/tests/joining.nix {
  inherit self pkgs;
  inherit (pkgs) lib;
  installer = true;
  previousPackage = pkgs.callPackage ./prior/nix/package.nix { version = "previous"; };
}
```

Build the check with `nix build --impure -f ./test.nix --no-link -L` on a machine with KVM. The guest starts with the previous package. Each temporary system activation must select the expected package and preserve the machine key, secondary role, group membership, friend access and a file in the friend's home. This uses `switch-to-configuration test`. It does not install a boot entry or test an operating system or kernel upgrade.
