"""Fast shell start (`box tune shell`): every agent command starts a shell."""

import os
import re
import shutil
import subprocess
import time

from sbboxcore import HOME

# Agents (Codex, OpenCode, ...) start a login shell for every command they run, so shell start-up is paid
# hundreds of times a turn. The usual culprit is nvm sourced eagerly from ~/.bashrc (~100 ms, often twice).
# `box tune shell` swaps those lines for a block that puts nvm's default Node on PATH directly (a few ms) and loads
# the real nvm the first time someone types `nvm`. It keeps a backup and undoes itself if `node` changes.

SHELL_FILES = (".bashrc", ".bash_profile", ".profile")
NVM_LINE_RE = re.compile(r"nvm\.sh|NVM_DIR/bash_completion|^\s*export\s+NVM_DIR=|^\s*nvm\s+use\b")
FAST_NVM_BEGIN = "# >>> treehouse: fast nvm (box tune shell) >>>"
FAST_NVM_END = "# <<< treehouse: fast nvm <<<"
FAST_NVM = FAST_NVM_BEGIN + """
# nvm's default Node goes on PATH right away; the full nvm (slow to load) loads the first time you type `nvm`.
export NVM_DIR="$HOME/.nvm"
_tb_nvm_default() {
  local a=default n=0 v d
  while [ $n -lt 6 ] && [ -f "$NVM_DIR/alias/$a" ]; do read -r v < "$NVM_DIR/alias/$a"; a=$v; n=$((n+1)); done
  case $a in node|stable|lts/*|"") a=v ;; v*) ;; *) a=v$a ;; esac
  [ -d "$NVM_DIR/versions/node/$a" ] && { echo "$NVM_DIR/versions/node/$a"; return; }
  for d in "$NVM_DIR/versions/node/$a"*; do [ -d "$d" ] && echo "$d"; done | sort -V | tail -n 1
}
_tb_d=$(_tb_nvm_default)
if [ -n "$_tb_d" ]; then
  case ":$PATH:" in *":$_tb_d/bin:"*) ;; *) PATH="$_tb_d/bin:$PATH" ;; esac
  export NVM_BIN="$_tb_d/bin"
fi
unset _tb_d; unset -f _tb_nvm_default
nvm() { unset -f nvm; [ -s "$NVM_DIR/nvm.sh" ] && . "$NVM_DIR/nvm.sh"; nvm "$@"; }
""" + FAST_NVM_END


def eager_nvm_files(home=None):
    """Shell files of this account that load nvm the slow way."""
    out = []
    for name in SHELL_FILES:
        try:
            with open(os.path.join(home or HOME, name)) as f:
                text = f.read()
        except OSError:
            continue
        body = re.sub(re.escape(FAST_NVM_BEGIN) + r".*?" + re.escape(FAST_NVM_END), "", text, flags=re.S)
        if re.search(r"^[^#\n]*nvm\.sh", body, re.M):
            out.append(name)
    return out


def shell_probe(home=None):
    """(median ms of `bash -lc true`, what `node` is in a login shell)."""
    env = dict(os.environ, HOME=home or HOME)
    times = []
    for _ in range(3):
        t = time.monotonic()
        subprocess.run(["bash", "-lc", "true"], capture_output=True, timeout=30, cwd=env["HOME"], env=env)
        times.append((time.monotonic() - t) * 1000)
    r = subprocess.run(["bash", "-lc", "command -v node && node --version"], capture_output=True, text=True,
                       timeout=30, cwd=env["HOME"], env=env)
    return sorted(times)[1], " ".join(r.stdout.split())


def fast_nvm_rewrite(text, block=True):
    """(text with every eager nvm line removed and, if block, one FAST_NVM block where the first one was, changed?)
    No eager lines = nothing to do: the text comes back as it is (an existing block stays)."""
    original = text
    text = re.sub(r"\n?" + re.escape(FAST_NVM_BEGIN) + r".*?" + re.escape(FAST_NVM_END), "", text, flags=re.S)
    # `if [ -s "$NVM_DIR/nvm.sh" ]; then . "$NVM_DIR/nvm.sh"; fi` over several lines: the whole block goes, not
    # only its nvm lines (an orphan `fi` breaks every interactive shell)
    text = NVM_IF_BLOCK_RE.sub(lambda m: m.group(1) + "export NVM_DIR=x  # nvm\n", text)
    out, placed = [], False
    for ln in text.split("\n"):
        if not ln.lstrip().startswith("#") and NVM_LINE_RE.search(ln):
            if block and not placed:
                out.append(FAST_NVM)
            placed = True
            continue
        out.append(ln)
    if not placed:
        return original, False
    return "\n".join(out), True


# each body line matches exactly one way (blank/comment, or a non-comment line naming nvm.sh, checked by a
# lookahead), so a long block with no `fi` fails in linear time instead of trying 2^lines splits
NVM_IF_BLOCK_RE = re.compile(r"(^|\n)[ \t]*if\b[^\n]*(?:nvm|NVM_DIR)[^\n]*\bthen[ \t]*\n"
                             r"(?:[ \t]*(?:#[^\n]*)?\n"
                             r"|[ \t]*(?=[^#\s])(?=[^\n]*(?:nvm\.sh|NVM_DIR/bash_completion))[^\n]*\n)*"
                             r"[ \t]*fi\b[^\n]*(?=\n|$)")


def shell_syntax_ok(path):
    """bash -n: the file still parses (a rewrite must never leave a shell that prints a syntax error)."""
    try:
        return subprocess.run(["bash", "-n", path], capture_output=True, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return True   # no bash to ask: nothing to compare with


def tune_shell(home=None):
    """Rewrite slow nvm loading; returns a message. Undoes itself if `node` would change."""
    home = home or HOME
    files = eager_nvm_files(home)
    before_ms, before_node = shell_probe(home)
    if not files:
        return True, (f"Shell start: {before_ms:.0f} ms. No slow nvm loading found."
                      + ("" if before_ms < 60 else " Something else is slow: find it with `bash -lxc true 2>&1 | less` "
                         "(conda/pyenv/rbenv init, big completions) and load it lazily."))
    backup = os.path.join(home, ".sharedbox", "backup", time.strftime("shell-%Y%m%d-%H%M%S"))
    os.makedirs(backup, exist_ok=True)
    originals, parsed = {}, {}
    for name in files:
        path = os.path.join(home, name)
        with open(path) as f:
            originals[name] = f.read()
        shutil.copy2(path, os.path.join(backup, name))
        parsed[name] = shell_syntax_ok(path)   # one that already fails `bash -n` (e.g. zsh syntax) is judged by that
    first = True
    for name in SHELL_FILES:  # one block in total, in the first file that had nvm; the others only lose the lines
        if name in originals:
            new, _ = fast_nvm_rewrite(originals[name], block=first)
            first = False
            with open(os.path.join(home, name), "w") as f:
                f.write(new)
    broken = [n for n in originals if parsed[n] and not shell_syntax_ok(os.path.join(home, n))]
    if broken:
        for name, text in originals.items():
            with open(os.path.join(home, name), "w") as f:
                f.write(text)
        return False, (f"undone: the rewrite would have left {', '.join('~/' + n for n in broken)} with a syntax error "
                       "(its nvm loading is laid out in a way this can't rewrite). Your files are back as they were.")
    after_ms, after_node = shell_probe(home)
    if after_node != before_node:
        for name, text in originals.items():
            with open(os.path.join(home, name), "w") as f:
                f.write(text)
        return False, (f"undone: `node` would have changed ({before_node or 'none'} -> {after_node or 'none'}). "
                       "Your files are back as they were.")
    return True, (f"Shell start: {before_ms:.0f} ms -> {after_ms:.0f} ms (every command an agent runs pays this). "
                  f"Same Node: {after_node or 'none'}. Changed: {', '.join('~/' + f for f in files)}; backup in {backup}.")
