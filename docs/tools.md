# Command line tools on a treehouse machine

Everything here is on every account's PATH after the install. `box help requests` tells an agent the same in short, and
`box install PKG` adds any other [nixpkgs](https://search.nixos.org/packages) package to your own account.

**Set** says when it is there: *minimal* and *full* are `services.treehouse.devbox.profile` (full is the default and
includes minimal), *always* comes with treehouse itself. **Package** is the nixpkgs name, or where else it comes from.
A test keeps this list equal to what is installed (`tests/test_tools_doc.py`).

## Coding agents

Updated every night, separately from the system.

| Command | What it is | Package |
|---|---|---|
| `claude` | Claude Code | npm |
| `codex` | OpenAI Codex | npm |
| `opencode` | opencode | npm |
| `antigravity`, `agy` | Google Antigravity | Google's download |
| `t3` | T3 Code | npm |

## treehouse's own

| Command | What it does |
|---|---|
| `box` | everything about the machine: status, servers, sign-ins, sharing, other machines (`box help`) |
| `heavy` | runs a build or test suite so that it stops first when memory runs out, never your agent |
| `treehouse-switch`, `treehouse-setup` | apply a changed machine configuration; set a machine up |

## Search, files and text

| Command | What it does | Set | Package |
|---|---|---|---|
| `rg` | search text in files, fast | minimal | `ripgrep` |
| `fd` | find files by name | minimal | `fd` |
| `ast-grep` | search and rewrite code by its structure | minimal | `ast-grep` |
| `fzf` | pick from a list by typing | full | `fzf` |
| `bat` | show a file with colours and line numbers | full | `bat` |
| `delta` | readable diffs | full | `delta` |
| `sd` | find and replace, simpler than sed | full | `sd` |
| `sed`, `awk` | edit and process text | minimal | `gnused`, `gawk` |
| `tree`, `dust` | show a folder as a tree; what takes up space | minimal, full | `tree`, `dust` |
| `file`, `xxd` | what kind of file it is; its bytes in hex | minimal | `file`, `unixtools.xxd` |
| `typos` | spell checker for code | minimal | `typos` |
| `entr`, `inotifywait` | run something when a file changes | full | `entr`, `inotify-tools` |
| `zip`, `unzip`, `7z`, `7zz`, `xz`, `zstd` | pack and unpack | minimal | `zip`, `unzip`, `p7zip`, `_7zz`, `xz`, `zstd` |
| `rsync` | copy folders, also between machines | minimal | `rsync` |
| `getfacl`, `setfacl` | detailed file permissions | minimal | `acl` |

## Data

| Command | What it does | Set | Package |
|---|---|---|---|
| `jq`, `yq` | read and change JSON; YAML, TOML and XML | minimal | `jq`, `yq-go` |
| `duckdb` | SQL straight on CSV, Parquet and JSON files | minimal | `duckdb` |
| `sqlite3`, `sqlite-utils` | SQLite databases | minimal, full | `sqlite`, `sqlite-utils` |
| `psql`, `pg_dump` | PostgreSQL | full | `postgresql` |
| `redis-cli` | Redis | full | `redis` |
| `mariadb`, `mysql` | MySQL and MariaDB client | full | `mariadb.client` |
| `mlr` | CSV and JSON tables on the command line | full | `miller` |
| `jc` | turns the output of common commands into JSON | full | `jc` |

## Git and the web

| Command | What it does | Set | Package |
|---|---|---|---|
| `git`, `git-lfs` | version control; big files in it | minimal | `git`, `git-lfs` |
| `gh` | GitHub: pull requests, issues, CI | minimal | `gh` |
| `actionlint` | checks GitHub Actions files | minimal | `actionlint` |
| `gitleaks` | finds passwords and keys in code | full | `gitleaks` |
| `curl`, `wget` | download | minimal | `curl`, `wget` |
| `xh` | web requests with readable output | full | `xh` |
| `dig`, `nslookup` | look up domain names | minimal | `dnsutils` |
| `nc`, `socat` | raw network connections | minimal, full | `netcat-openbsd`, `socat` |
| `mkcert` | trusted certificates for local https | full | `mkcert` |
| `cloudflared` | Cloudflare Tunnel | always | `cloudflared` |
| `ssh`, `openssl` | remote shells; certificates and encryption | always | `openssh`, `openssl` |
| `ip`, `ethtool`, `iw` | network cards and Wi-Fi | always | `iproute2`, `ethtool`, `iw` |

## Languages and packages

| Command | What it does | Set | Package |
|---|---|---|---|
| `node`, `npm`, `npx` | Node.js 24 | minimal | `nodejs_24` |
| `pnpm` | faster npm that shares packages between projects | minimal | `pnpm` |
| `bun`, `bunx` | JavaScript runtime, bundler and test runner | minimal | `bun` |
| `python3`, `python` | Python, in the full set with NumPy, Pillow and OpenCV (`import numpy, PIL, cv2`) | minimal | `python3` |
| `uv`, `uvx`, `pipx` | Python packages, environments and tools | minimal | `uv`, `pipx` |
| `go`, `gofmt`, `gopls` | Go and its language server | minimal, full | `go`, `gopls` |
| `rustup`, `cargo`, `rustc` | Rust | minimal | `rustup` |
| `gcc`, `g++`, `clang` | C and C++ | minimal | `gcc`, `clang` |
| `java`, `mvn` | Java 25 and Maven | full | `jdk25`, `maven` |
| `dotnet` | .NET 10 | full | `dotnet-sdk_10` |
| `ruby`, `php`, `lua` | Ruby, PHP, Lua | full | `ruby`, `php`, `lua5_4` |
| `elixir`, `erl` | Elixir and Erlang | full | `elixir`, `erlang` |
| `nasm` | assembler | full | `nasm` |

## Building and checking code

| Command | What it does | Set | Package |
|---|---|---|---|
| `make`, `cmake`, `ninja`, `just` | build tools; `just` runs a project's own commands | minimal, full | `gnumake`, `cmake`, `ninja`, `just` |
| `pkg-config`, `patchelf`, `protoc` | find libraries; adjust programs; Protocol Buffers | minimal | `pkg-config`, `patchelf`, `protobuf` |
| `mold`, `ld.lld` | fast linkers | minimal | `mold`, `lld` |
| `ccache`, `sccache` | reuse earlier compiles | minimal, full | `ccache`, `sccache` |
| `biome` | formats and checks JavaScript and TypeScript | minimal | `biome` |
| `oxlint` | very fast JavaScript checks | minimal | `oxlint` |
| `prettier` | formats JavaScript, CSS, HTML, Markdown and more | minimal | `prettier` |
| `ruff` | formats and checks Python | minimal | `ruff` |
| `ty` | Python type checker | full | uv |
| `shellcheck`, `shfmt` | check and format shell scripts | minimal, full | `shellcheck`, `shfmt` |
| `clang-format`, `clang-tidy`, `clangd` | format, check and understand C and C++ | full | `clang-tools` |
| `hyperfine` | measures how long commands take | full | `hyperfine` |
| `gdb`, `strace`, `valgrind` | debug programs | minimal, full | `gdb`, `strace`, `valgrind` |

## Images, video and documents

| Command | What it does | Set | Package |
|---|---|---|---|
| `ffmpeg`, `ffprobe` | video and sound | full | `ffmpeg` |
| `magick`, `convert`, `identify` | images | full | `imagemagick` |
| `exiftool` | details stored in photos and files | full | `exiftool` |
| `tesseract` | text from images | full | `tesseract` |
| `pdftotext`, `pdftoppm`, `qpdf`, `gs` | read, convert and change PDFs | full | `poppler-utils`, `qpdf`, `ghostscript` |
| `pandoc` | converts documents | full | `pandoc` |
| `soffice` | LibreOffice, also without a window | full | `libreoffice` |
| `pdflatex`, `xelatex`, `latexmk` | LaTeX | full | `texliveMedium` |
| `dot` | draws graphs | full | `graphviz` |

## Browsers, screens and phones

| Command | What it does | Set | Package |
|---|---|---|---|
| `chromium` | browser, also without a window | minimal | `chromium` |
| `Xvfb`, `xvfb-run` | a screen in memory, for programs that need a window | minimal | `xorg-server`, `xvfb-run` |
| `Xvnc`, `jwm` | what `box screen` uses: a screen you can watch and take over | full | `tigervnc`, `jwm` |
| `adb`, `fastboot` | Android phones, over USB or Wi-Fi | full | `android-tools` |

## Running and watching things

| Command | What it does | Set | Package |
|---|---|---|---|
| `tmux` | terminals that stay open | minimal | `tmux` |
| `docker` | containers | minimal | NixOS |
| `qemu-system-x86_64`, `qemu-img` | virtual machines | full | `qemu` |
| `bwrap`, `pasta` | run a program closed off from the rest | minimal | `bubblewrap`, `passt` |
| `htop`, `btop`, `iotop` | what uses the processor, memory and disk | minimal | `htop`, `btop`, `iotop` |
| `ps`, `pgrep`, `pstree`, `lsof` | running programs and the files and ports they use | always | `procps`, `psmisc`, `lsof` |
| `iostat`, `mpstat`, `sar` | use over time | minimal | `sysstat` |
| `parallel`, `pv`, `bc` | many commands at once; progress of a pipe; calculator | full, minimal | `parallel`, `pv`, `bc` |
| `age` | encrypt files | full | `age` |
| `restic` | backups | always | `restic` |

## Hardware

| Command | What it does | Set | Package |
|---|---|---|---|
| `lspci`, `lsusb` | what is built in and plugged in | minimal | `pciutils`, `usbutils` |
| `sensors` | temperatures and fans | minimal | `lm_sensors` |
| `smartctl`, `nvme` | health of drives | always, minimal | `smartmontools`, `nvme-cli` |
| `dmidecode`, `efibootmgr` | board and memory details; boot entries | minimal | `dmidecode`, `efibootmgr` |
| `which`, `getent`, `lsblk`, `useradd` | small system commands | always | `which`, `getent`, `util-linux`, `shadow` |

## Not installed

- **The Android SDK and emulator**: set `TOOLS_ANDROID = "1"` in `services.treehouse.settings`.
- **Headers of system libraries**: `nix-shell -p openssl pkg-config --run "CMD"` with the libraries a build names.
- **Playwright**: projects bring their own; its downloaded browsers run here as they are.
