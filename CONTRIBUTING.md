# Contributing to sharedbox

Thanks for helping! sharedbox is deliberately boring tech: stdlib Python 3.12+, bash and systemd.
No build step, no dependencies to install.

## Ground rules

- **Never break a live box.** `install.sh` (run at every boot and switch, docs/nixos.md section 4) must stay idempotent.
  It must never restart or edit sshd, tailscaled, networking or the firewall, and never reboot.
- **Root does as little as possible.** Anything that touches a friend's files runs *as that friend*
  (`setpriv`), never as root.
- **Friends are non-technical by default.** If a feature needs a terminal, it also needs a browser path
  or an agent path.
- **Stdlib only** in `lib/`. If you really need a dependency, open an issue first.
- **NixOS only.** Packages, units and kernel settings belong in `nix/`.

## Checking your change

```bash
uv run --no-project --with ruff ruff check --select E9,F lib/*.py lib/box lib/sharedbox-*
bash -n install.sh
python3 -m unittest discover -s tests   # stdlib-only unit tests, no root or network
python3 tests/e2e_gate.py .              # the real gate against fake logins and backends
# the real gate + web pages in Chromium: every link, button and form, per persona (--quick: one level deep)
uv run --no-project --with playwright python tests/e2e_browser.py . --shots /tmp/shots
nix flake check                          # evaluation check and the NixOS VM tests (docs/nixos.md section 9)
sudo ./install.sh --state-only           # on a treehouse machine, a dry run: read what it would do
```

Then test on a throwaway NixOS VM, and walk through the join page with a second Tailscale account.

## Commits and PRs

- One logical change per commit, with the subject prefixed by area: `web:`, `box:`, `admin:`,
  `janitor:`, `tools:`, `install:`, `rules:`, `docs:`.
- Say in the PR what you tested and where.
- A PR description is a durable record: what was built, removed and changed (a before -> after table for anything
  people see), the reason for each decision, how it was tested, known limits and follow-ups.
- Give reasons, not people: write the technical or product reason for a decision. Never write "as requested", "per X" or
  similar in PRs, commit messages or code comments, and never quote someone's prompts or reactions. Use neutral terms
  ("the owner account", "linked machines"), not possessives of a person.

## What GitHub checks

`.github/workflows/checks.yml` runs the quick checks (3 minutes) for every pull request and every push to main. When they
pass, a pull request also gets the NixOS VM tests its files need (`.github/vm_tests.py` has the rules; add a new test
there). A draft gets the quick checks only, so keep work in progress a draft and push finished steps, not every edit.
`gh workflow run checks --ref BRANCH` runs all of them. The nightly runs all of them on main.

## Releases

Tags are `nixos-vX.Y.Z` and `nixos-vX.Y.Z-nightly.YYYYMMDD.N` (`RELEASE_LINE` = `nixos`), starting at 3.0.0; read them
for the plain `vX.Y.Z` below. Plain `vX.Y.Z` tags and the `release/2.4` branch are history, from before treehouse was
NixOS only: they stay published, get no more releases, and never get a tag again (an old machine that still follows them
would install it).

Every machine installs the newest stable release by itself the night it comes out (`sharedbox-update --auto`),
so a stable release is what ships; merging to main alone reaches no machine. Two kinds:

- **Nightly (automatic).** `.github/workflows/nightly.yml` runs every night before machines update. When main
  moved since the newest release, it runs every VM test on that commit; when they pass, it publishes a GitHub pre-release
  `vX.Y.Z-nightly.YYYYMMDD.N` (X.Y.Z = the next minor after the newest stable), notes listing each pull request.
  Only machines with `UPDATE_FOLLOW=nightly` install nightlies; they test what the next stable will be.
  `gh workflow run nightly` makes one now. It also builds the USB installer image and installs a machine from it
  (`.github/workflows/image.yml`); the release gets exactly the file that passed.
- **Stable (by hand).** Made by a person when a nightly has run well. Version `vMAJOR.MINOR.PATCH`: major when
  people must notice (a feature removed, a new requirement, settings converted), minor for new features, patch
  for fixes only. Other pre-releases (`v2.1.0-rc1`) are never installed by themselves.
- **Security (automatic, NixOS line).** `.github/workflows/security.yml`: the newest stable with newer packages only, as
  the next patch version, after every VM test passed (docs/nixos.md, section 6). Off until the owner sets the
  repository variable `SECURITY_RELEASES` to `on`; any other value stops it again. GitHub stops scheduled workflows after
  60 days without a commit in the repository. Machines install the highest `nixos-v*` tag, so those tags should be
  protected against being moved or deleted (repository Settings > Rules).
- Making a stable one: first bring main's packages up to date (`nix flake update nixpkgs`), since a
  release may not go back to older ones. `python3 .github/release.py notes <nightly tag>` prints every pull request since the last
  stable as a draft; rewrite it per the next point, then `gh release create vX.Y.Z --target <that nightly's
  commit> --title "treehouse X.Y.Z" --notes-file NOTES.md`. A pull request body may carry a `## Release note`
  section in plain words; the draft uses it in place of the title.
  The release then gets its installer image by itself (`release-image.yml`): the one of the nightly made of the same commit, or one that
  is built and tested first. Until it is there, new sticks use the release before it.
- Notes are for people, not agents: what's new with measured numbers first, then what changed or was removed and
  what to do about it. Plain words, no commit hashes or config keys.
- Never move or delete a published tag; a bad release is fixed by the next patch release.

## Words people read

Use the glossary in [docs/glossary.md](docs/glossary.md) (generated from `GLOSSARY` in lib/sbcommon.py) for every
page, `box` message, help topic and agent rule. `tests/test_ui_lint.py` fails on internal names (config keys,
`sudo` commands, "sharedbox", "provisioner") in user-facing text.

## Withdrawing a release

When the next patch release takes longer than the damage allows: `python3 .github/release.py withdraw nixos-vX.Y.Z "One
sentence that says why."` prints what machines will do, and with `--publish` does it, for good. Machines that don't have
the release skip it from then on; those on it go to the best other version the next night, like any update (docs/nixos.md section 6).
Then release the fix: every newer release ends the matter.

`share/update-floor` is the lowest version a machine that ran this one may go back to. Raise it to the version being made when
its migration writes something older versions can't read, or when it closes a hole nobody may reopen. Never below 3.1.0:
older versions don't know about withdrawals and would install the bad one again.

## The design rule: agents do the work

People using treehouse (owners and friends) should never set things up by hand. Their AI agent, on the box or
on their own laptop, does ~all of it; the human only clicks a link or types a code they were emailed.

- Design the agent path first: a copyable prompt plus non-interactive commands with `--json` output.
  Then the smallest possible human step.
- No screens that ask people to paste tokens, open a terminal, run sudo, or know what SSH is.
- The website is a dashboard first. Every page needs an obvious next step; no dead ends, no jargon.
- Agent rules stay lean (`share/AGENTS.md`, ~1k tokens, loaded every session); details go in
  `share/HELP.md` (`box help <topic>`), read on demand.
- Before shipping, walk the flow as a non-technical friend and as their agent.

## Install numbers

Installs are counted by downloads of the empty files on the `install-counter` release (`install` once per
machine on its first successful install, `install-failed` on a failed `--apply`):

    gh api repos/mh-anwar/treehouse/releases/tags/install-counter --jq '.assets[] | "\(.name): \(.download_count)"'

Clones over the last 14 days: `gh api repos/mh-anwar/treehouse/traffic/clones --jq '.count, .uniques'`.
Failed installs and other agent reports arrive as issues titled `[agent report] ...`.
