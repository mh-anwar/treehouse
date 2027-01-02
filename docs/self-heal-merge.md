# Automatic merges for repairs

Off by default. A treehouse installation never gets merge rights by joining a group. A maintainer can let one
isolated repair agent sign fixes for this repository. The agent opens a pull request. GitHub verifies the
signature and tests before merging. A merge makes no release and changes no running machine.

There are two ways. The short one uses the maintainer's own GitHub sign-in. The signed one suits an isolated repair
agent without any right to merge.

## The short way

For a maintainer whose account can already merge in the repository. In `~/.config/treehouse/repair-signer.json` of
that account, on **one** machine with T3 Code:

```json
{"repo": "ada/treehouse", "merge": true}
```

Every 10 minutes treehouse (`lib/sbhealmerge.py`) looks at that account's open `self-heal(area): ...` pull requests that carry a
`Self-healed:` trailer. It brings the oldest healthy one up to date with main, waits for its checks and merges it when GitHub
calls it clean. One at a time. It stays within the branch rules and merges exactly the commit that was checked.
Keep the ruleset from step 1 below, it is what makes the checks count.

It leaves alone: drafts, forks, other people's pull requests, requested changes, conflicts, a failed check, and anything that
touches `.github/`, `share/crash-review/`, the top-level agent instructions or this feature itself. To hold one repair, make it a
draft. To stop all of them, remove `"merge": true`.

Everything that can open pull requests as this account can then get a passing repair merged. That is the same
trust the account's sign-in already carries. Use the signed way where it isn't.

## The signed way: one-time setup for a maintainer

1. Apply an active GitHub branch ruleset to `main`. Require both `lint` and `vm` in the same rule and
   turn on **Require branches to be up to date before merging**. Give GitHub Actions no bypass.
   The gate reads the effective branch rules. Classic protection alone does not qualify.
   Allow merge commits. Keep review requirements for anything that needs a second person. The workflow has no
   bypass. Strict branch protection covers the interval between the last read of the base and GitHub's merge.
2. Give only the dedicated repair agent access to a new Ed25519 signing key. Use an isolated account or signing
   service. Do not share the key or its SSH agent socket with build jobs, ordinary agent sessions or other machines.
   A process with the same signing access has the same authority. Never reuse a machine key or a personal Git key.
3. Set the repository **Actions variable** `SELF_HEAL_SIGNER` to the two public fields from the key's public file,
   `ssh-ed25519` and the base64 value separated by one space. Omit the comment. Keep the private key out of GitHub.
   Give the repair agent the path to its signing key in `TREEHOUSE_REPAIR_SIGNER` and the exact repository name
   in `TREEHOUSE_REPAIR_REPO` (for example `ada/treehouse`). Other accounts need no setup.
   For the threads treehouse starts itself (`box problems`, `box crash`), put both in `~/.config/treehouse/repair-signer.json` of the
   account they run in: `{"key": "/path/to/key", "repo": "ada/treehouse"}`. The key file belongs to that account, mode 0600. Every
   process of that account can then sign, so do this only where the account's own GitHub sign-in can already merge there; an
   isolated account is stricter.
4. To turn this off, remove the variable and cancel any running **Merge signed repairs** jobs. To rotate the key,
   replace the public value and restart the isolated agent with the matching signer. A changed key requires a new
   signature for pending fixes.

## How a repair gets authorized

Use the repair instructions from the trusted main branch. Open a draft from a branch in the same repository so the
pull request has a number. Check the full diff and tests against the current main commit. The fix must be a single
commit directly on it. Use the usual `self-heal(area): description` subject. In the final commit message include
these trailers, with the actual incident key, repository and pull request number, before any required closing credit.

```text
Self-healed: 0123456789abcdef
Healed-by: repair agent
Treehouse-Auto-Merge: ada/treehouse#7
```

Pass that complete message on standard input to
`git -c gpg.format=ssh -c user.signingkey="$TREEHOUSE_REPAIR_SIGNER" commit --amend -S -F -`.
Update only the repair branch with an explicit lease on its previous head, then mark the pull request ready.
Keep the signing environment away from hooks and code supplied by the proposed change. Never sign someone else's
diff. If main advances, rebase, inspect, test and sign again. Normal pull requests can still be merged by hand.

## What the workflow enforces

The workflow runs from main and reads the proposed commit only as Git data. It uses no artifacts, scripts, caches or
workflow definitions from the pull request. The repository name and request number are covered by the signature.
The title, label, user name and trailers alone grant no authority. Changes to GitHub automation, crash-review rules
or top-level agent instructions always stay for a maintainer.

Only the latest successful attempt of `checks.yml` on the exact head and base counts. The lint job includes unit
tests and the end-to-end gate check. When the trusted test selector requires virtual machines, exactly
those jobs and their summary `vm` must pass too. A draft, fork, review hold, outdated base, missing evidence or failed verification leaves the request open.
The merge request pins the verified head. If a job failed or GitHub hadn't computed mergeability yet, rerun all
checks on the ready pull request after resolving the cause.

The workflow starts checks on main explicitly because a merge by the built-in GitHub token does not start the
usual push workflow. A failure of that last step leaves the merge in place and the nightly release waiting.
Start the checks workflow on main again to unblock it.
