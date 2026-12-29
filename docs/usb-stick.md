# A new machine from a USB stick (instructions for an AI agent)

You are an agent on a person's own computer (macOS, Linux or Windows), or on a treehouse machine the stick is plugged
into. For a new owner, start with [the first-machine guide](getting-started.md). The target is an x86-64 PC
with UEFI and Secure Boot off. The person approves one plan and boots from the stick. With working internet,
a one-use Tailscale key and an eligible drive, setup can finish unattended. Without the key, the person signs in
on screen. An ambiguous drive or a failed check can still require attention.

## Rules
- **Look first, then one plan, then one go.** `treehouse-stick plan` prints everything that gets erased, every sign-in
  and everything that is copied. Show it as it is (send the whole text), and wait for a clear yes to *that* plan.
  Naming a drive, a machine or a stick is not a yes, and neither is an earlier go: a changed plan needs a new one.
- **Never write a drive any other way** (no `dd`, no `diskutil`, no partition tool), and never help the program past a
  drive it refuses. It only takes a removable USB stick that nothing uses.
- **No secrets in the chat.** `treehouse-stick secret ...` opens a private window, or takes a file from your own
  secret prompt.
- Don't guess the PC's drives. If it has several and the person wants a certain one, ask for its model and the end of
  its serial number (on its label), and pass `--drive`.

## 1. Look
On a treehouse machine `treehouse-stick` is already there. Anywhere else (Python 3.9 or newer; on Windows use
`python`, not a Linux inside Windows, which can't see USB sticks):

    curl -fsSL -o treehouse-stick.py https://raw.githubusercontent.com/mh-anwar/treehouse/main/nix/tools/treehouse-stick
    python3 treehouse-stick.py look --json

It changes nothing. No Python on a Mac: `curl -LsSf https://astral.sh/uv/install.sh | env UV_INSTALL_DIR=/tmp/uv
INSTALLER_NO_MODIFY_PATH=1 sh`, then `/tmp/uv/uv run --python 3.13 treehouse-stick.py ...`.

`sticks` are the ones that can be used, with what is on them now; `refused` says why others can't. No stick there: ask
for one of 4 GB or more and look again. If macOS says the stick isn't readable, the person clicks **Ignore**, never
**Initialize**.

## 2. Decide, and ask only what you can't know
| Answer | Take this unless the person said something else |
|---|---|
| `--host` | A short name that isn't in `tailscale_machines` |
| `--owner` | `account` from `look` |
| `--keys FILE` | The person's own public key(s) from `ssh_keys`, not keys made for one job. None: `--new-key` makes one |
| `--zone` | This computer's (Windows: translate `tzutil /g`) |
| `--passwordless-sudo` | Include only if the person wants agents on that account to have full control without a password |
| `--wifi NAME` | Only when the new machine has no network cable. Then `secret wifi-password` |
| `--drive MODEL:END` | For a specific drive the person agreed to erase. Required for unattended installation over existing data |
| Tailscale | No key: the new machine shows a code to scan. A PC without a screen, or one that joins other machines, needs a key: the person opens https://login.tailscale.com/admin/settings/keys, clicks **Generate auth key** (Reusable: off) and pastes it into the window of `secret tailscale-key` |
| `--join-code-file FILE` | For unattended joining, use a private file with the code from `box machines add NAME --hours 24 --json` and a one-time Tailscale key. The installer checks membership before erasing a drive. Remove the private file after use. |
| `--join MAIN [--others A,B]` | When they already have treehouse machines. On a treehouse machine also `--like-this-machine` |

Keep any Wi-Fi password, Tailscale key or joining code supplied through a file private. On Linux and macOS it must be a regular file owned by the current account with mode 0600 or 0400. On Windows only this account, Administrators and SYSTEM may have access. The tool checks again before writing. Remove those source files when finished.

## 3. Plan and go

    treehouse-stick plan --stick DEV --host oakbox --owner ada --keys ~/.ssh/id_ed25519.pub --passwordless-sudo --json

The example grants passwordless sudo. Omit that flag unless the owner wants it. The plan checks names,
the time zone, keys and the format of network credentials. The PC checks the actual connection, any
joining code and the installation drive before erasing it. Send `plan` to the person. After their go, in the background (a download of about 2 GB, then writing
and reading back):

    treehouse-stick make --go CODE --json

`treehouse-stick status --json` says how far it is: `download`, `open`, `write`, `read back`, `done` or `failed` with
a `message`. At `open` the computer may ask for a password in a window of its own. Tell the person before:
- **macOS**: one window, "authopen wants to make changes": the Mac's password, or Touch ID. There is no way to write
  to a drive without it.
- **Windows**: one window, "Do you want to allow this app to make changes": Yes.
- **Linux**: the desktop's password window. On a treehouse machine whose owner account has full control: nothing.

`done` means every byte was read back from the stick and compared. The download and all secrets are deleted here by
then, except for source files you supplied yourself. Not going on with a plan: `treehouse-stick forget`.

## 4. At the PC (the person)
1. Plug the stick in, start the PC and open its boot menu (often F12, F9 or Esc). Pick the entry with the stick's name
   (UEFI). Secure Boot has to be off.
2. The screen shows progress, whether anything was erased and a code like **TH-21**. If it says
   **YOUR TURN** or **SOMETHING BROKE**, ask for the TH code and look it up in
   [screen-codes.md](screen-codes.md). Keep QR codes and sign-in details out of photos.
3. It restarts by itself into the new machine. The stick can stay in or come out. The login screen goes on with the
   setup, shows a Tailscale code if sign-in is needed, and says **READY** in the end, or **READY, BUT SOMETHING IS MISSING** with
   what is missing.

## 5. Check, then hand over
Use the chosen owner and host in place of the example names. Once it is in Tailscale, check
`ssh ada@oakbox treehouse-screen --json` until `kind` is `ready` (`partly`: fix what
`data.missing` names). Apply the chosen access and notification settings from [INSTALL.md](../INSTALL.md)
step 3, then continue from step 4. For a joining machine, check the main machine's shared settings and
`box machines check` before applying any local overrides. Tell the person the dashboard's
address. Keep the stick private until you verify that it erased its answers. A failed write can leave
the Wi-Fi password and enrollment secrets on the stick.

## Choosing the installation drive

A named drive must match exactly one eligible disk. Without a name the installer reads the entire first
candidate, then the next if needed. Only a disk without partitions that reads entirely as zero or entirely
as 0xff qualifies. A large disk can take hours to check. To avoid that wait, include the approved drive
in the plan. An unreadable disk, a partial read or an unfinished installation from a previous boot needs
an explicit choice. Even with a single disk, if none qualifies, TH-14 waits for a choice and the word
ERASE at the keyboard or a new stick made with `--drive`.

## When this isn't possible
The plain image asks its questions on the PC's screen: `treehouse-stick image --out treehouse-installer.iso` downloads
and checks it, and any program that writes images to USB sticks can write it (also from the release page on GitHub).
