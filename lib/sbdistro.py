"""Distro layer: the few things sharedbox does differently on Debian/Ubuntu (apt) and Arch (pacman).

Stdlib only, safe to import unprivileged (nothing runs at import time). Root tools call the
package functions; the audit and health report call the read-only ones.

Families: "debian" (ID/ID_LIKE debian or ubuntu), "arch" (Arch and its derivatives), "nixos"
(the system is built from a configuration: treehouse never installs system packages there, it says
which ones to add to the configuration instead), everything else is "unknown": read-only checks
return "not supported" and package changes raise Unsupported with a message the installer shows.

Arch rules this module keeps:
  - never `pacman -Sy` on its own (partial upgrades break Arch). Installs use the sync database as it
    is (`pacman -S --needed`); if it is too old to download from, we warn and skip. Refreshing it is
    the owner's job, as part of a full `pacman -Syu`.
  - no automatic upgrades. Pending updates and "reboot required" are reported instead.
  - AUR packages are never installed (that would mean building as root); they are skipped with a note.

    python3 -I sbdistro.py shell        DISTRO_FAMILY=... lines for install.sh (eval)
    python3 -I sbdistro.py preflight    detected distro, package manager, missing tools + install commands
    python3 -I sbdistro.py refresh-lists [--dry-run]   Debian/Ubuntu: apt-get update when the lists are a day old
"""

import glob
import os
import re
import shlex
import shutil
import subprocess
import sys
import time

OS_RELEASE = "/etc/os-release"
DEBIAN_IDS = ("debian", "ubuntu")
ARCH_IDS = ("arch", "archarm", "manjaro", "endeavouros", "garuda", "cachyos")
NIXOS_IDS = ("nixos",)
NIXOS_BOOTED = "/run/booted-system"
NIXOS_PROFILE = "/nix/var/nix/profiles/system"
PACMAN_SYNC = "/var/lib/pacman/sync"
PACMAN_LOCK = "/var/lib/pacman/db.lck"
PACMAN_LOG = "/var/log/pacman.log"
APT_HISTORY = "/var/log/apt/history.log"
SYNC_DB_OLD_DAYS = 14

# Debian package name -> Arch package name, for everything sharedbox-tools installs by default
# (TOOLS_APT, TOOLS_APT_BROWSER, Android JDK, smartmontools) plus common `box request`s and the
# installer's required tools. Names not listed are used as-is. Arch libraries ship their headers,
# so "-dev" packages map to the library itself.
DEB_TO_ARCH = {
    # TOOLS_APT
    "git": "git", "gh": "github-cli", "tmux": "tmux", "curl": "curl",
    "build-essential": "base-devel", "python3-venv": "python", "python3-pip": "python-pip",
    "pipx": "python-pipx", "ripgrep": "ripgrep", "fd-find": "fd", "jq": "jq", "unzip": "unzip",
    "zip": "zip", "sqlite3": "sqlite", "htop": "htop", "nodejs": "nodejs", "npm": "npm",
    "golang-go": "go", "golang": "go", "rustup": "rustup",
    "mold": "mold", "lld": "lld", "ccache": "ccache", "passt": "passt",
    # BASE_PACKAGES
    "wget": "wget", "rsync": "rsync", "tree": "tree", "file": "file", "lsof": "lsof", "strace": "strace",
    "gdb": "gdb", "bc": "bc", "7zip": "7zip", "p7zip-full": "7zip", "bind9-dnsutils": "bind", "xz-utils": "xz", "zstd": "zstd", "shellcheck": "shellcheck",
    "patchelf": "patchelf", "acl": "acl", "ninja-build": "ninja", "clang": "clang",
    "protobuf-compiler": "protobuf", "python3-pytest": "python-pytest", "libbz2-dev": "bzip2",
    "libreadline-dev": "readline", "liblzma-dev": "xz", "libncurses-dev": "ncurses", "libxml2-dev": "libxml2",
    "libxslt1-dev": "libxslt", "libyaml-dev": "libyaml", "libpq-dev": "postgresql-libs",
    "libwebkit2gtk-4.1-dev": "webkit2gtk-4.1", "libgtk-3-dev": "gtk3", "librsvg2-dev": "librsvg",
    "libayatana-appindicator3-dev": "libayatana-appindicator", "libsoup-3.0-dev": "libsoup3",
    "libjavascriptcoregtk-4.1-dev": "webkit2gtk-4.1", "libdbus-1-dev": "dbus", "webkitgtk-webdriver": "webkit2gtk-4.1",
    "libgtk-4-1": "gtk4", "libgraphene-1.0-0": "graphene", "libevent-2.1-7t64": "libevent",
    "libgstreamer-plugins-bad1.0-0": "gst-plugins-bad-libs", "libflite1": "flite", "libavif16": "libavif",
    "libmanette-0.2-0": "libmanette", "libx264-165": "x264", "libwoff1": "woff2", "libopus0": "opus",
    "libhyphen0": "hyphen", "libenchant-2-2": "enchant", "libsecret-1-0": "libsecret", "gstreamer1.0-libav": "gst-libav",
    "ghostscript": "ghostscript", "qpdf": "qpdf", "pandoc": "pandoc-cli", "tesseract-ocr": "tesseract",
    "libimage-exiftool-perl": "perl-image-exiftool", "libreoffice-writer-nogui": "libreoffice-fresh",
    "libreoffice-calc-nogui": "libreoffice-fresh", "libreoffice-impress-nogui": "libreoffice-fresh",
    "texlive-latex-recommended": "texlive-latexrecommended", "texlive-latex-extra": "texlive-latexextra",
    "texlive-fonts-recommended": "texlive-fontsrecommended", "latexmk": "texlive-binextra",
    "fonts-noto-core": "noto-fonts", "fonts-noto-color-emoji": "noto-fonts-emoji", "fonts-dejavu-core": "ttf-dejavu",
    "default-mysql-client": "mariadb-clients", "poppler-utils": "poppler",
    "texlive-xetex": "texlive-xetex", "graphviz": "graphviz", "fonts-noto-cjk": "noto-fonts-cjk",
    "sqlite-utils": "sqlite-utils", "maven": "maven", "ruby-full": "ruby",
    "php-cli": "php", "dotnet-sdk-10.0": "dotnet-sdk", "elixir": "elixir", "erlang": "erlang", "lua5.4": "lua",
    "nasm": "nasm", "valgrind": "valgrind", "clangd": "clang", "clang-format": "clang", "clang-tidy": "clang",
    "gopls": "gopls", "qemu-system-x86": "qemu-system-x86", "qemu-utils": "qemu-img", "just": "just",
    "hyperfine": "hyperfine", "git-delta": "git-delta", "bat": "bat", "fzf": "fzf", "du-dust": "dust", "sd": "sd",
    "xh": "xh", "shfmt": "shfmt", "sccache": "sccache", "entr": "entr", "parallel": "parallel", "pv": "pv",
    "socat": "socat", "miller": "miller", "jc": "jc", "gitleaks": "gitleaks", "mkcert": "mkcert", "age": "age",
    "inotify-tools": "inotify-tools", "yq": "yq",
    # TOOLS_APT_BROWSER (atk and at-spi2-atk are part of at-spi2-core on Arch; libgbm is in mesa)
    "libnss3": "nss", "libatk1.0-0": "at-spi2-core", "libatk1.0-0t64": "at-spi2-core",
    "libatk-bridge2.0-0": "at-spi2-core", "libatk-bridge2.0-0t64": "at-spi2-core",
    "libatspi2.0-0": "at-spi2-core", "libatspi2.0-0t64": "at-spi2-core",
    "libxcomposite1": "libxcomposite", "libxdamage1": "libxdamage", "libxfixes3": "libxfixes",
    "libxrandr2": "libxrandr", "libasound2": "alsa-lib", "libasound2t64": "alsa-lib",
    "libgbm1": "mesa", "libxkbcommon0": "libxkbcommon", "libpango-1.0-0": "pango",
    "libcairo2": "cairo", "libcups2": "libcups", "libcups2t64": "libcups",
    "fonts-liberation": "ttf-liberation", "xvfb": "xorg-server-xvfb", "libdrm2": "libdrm",
    # TOOLS_ANDROID, health report
    "openjdk-21-jdk-headless": "jdk21-openjdk", "openjdk-21-jdk": "jdk21-openjdk",
    "openjdk-17-jdk-headless": "jdk17-openjdk", "default-jdk": "jdk-openjdk",
    "default-jdk-headless": "jdk-openjdk", "smartmontools": "smartmontools",
    # common requests
    "python3": "python", "python3-dev": "python", "pkg-config": "pkgconf", "libssl-dev": "openssl",
    "libffi-dev": "libffi", "zlib1g-dev": "zlib", "libsqlite3-dev": "sqlite", "cmake": "cmake",
    "ffmpeg": "ffmpeg", "imagemagick": "imagemagick", "postgresql-client": "postgresql-libs",
    "redis-tools": "valkey", "dnsutils": "bind", "netcat-openbsd": "openbsd-netcat",
    "chromium-browser": "chromium", "golang-1.22": "go",
    # installer requirements
    "openssh-client": "openssh", "openssh-server": "openssh", "iproute2": "iproute2",
    "procps": "procps-ng", "passwd": "shadow", "util-linux": "util-linux", "coreutils": "coreutils",
    "systemd": "systemd", "tailscale": "tailscale", "pacman-contrib": "pacman-contrib",
}

# What every treehouse machine installs (sharedbox-tools install, topped up by the nightly update), so every machine
# in BOXES offers agents the same tools. Two profiles (TOOLS_PROFILE): "minimal" = the first groups below, "full"
# (recommended, the default) = all of them, ~3.2 GB on a fresh Ubuntu 26.04; "off" = only TOOLS_APT. Debian names,
# translated with DEB_TO_ARCH on Arch; a name the distro doesn't have is skipped with a note, never failing the rest.
# In code, not sharedbox.conf, so machines installed long ago still get additions. TOOLS_APT adds to it.
# Where two tools do the same job, the list picks the faster modern one (xh over httpie, delta for diffs, sccache);
# modern tools that aren't distro packages are in sharedbox-tools (MODERN_NPM, MODERN_UV).
MINIMAL_PACKAGES = {
    "command line": "git gh tmux curl wget rsync tree file lsof strace gdb bc jq ripgrep fd-find unzip zip 7zip "
                    "xz-utils zstd htop sqlite3 shellcheck patchelf bind9-dnsutils netcat-openbsd acl",
    "builds": "build-essential pkg-config cmake ninja-build clang mold lld ccache protobuf-compiler",
    "languages": "python3-dev python3-venv python3-pip pipx python3-pytest nodejs npm golang-go rustup",
    "rootless containers": "passt",
}
FULL_PACKAGES = {
    "headers for native modules": "libssl-dev libffi-dev zlib1g-dev libsqlite3-dev libbz2-dev libreadline-dev "
                                  "liblzma-dev libncurses-dev libxml2-dev libxslt1-dev libyaml-dev libpq-dev",
    "desktop apps (Tauri, GTK, WebKit)": "libwebkit2gtk-4.1-dev libgtk-3-dev librsvg2-dev libayatana-appindicator3-dev "
                                         "libsoup-3.0-dev libjavascriptcoregtk-4.1-dev libdbus-1-dev webkitgtk-webdriver",
    "Playwright WebKit": "libgtk-4-1 libgraphene-1.0-0 libevent-2.1-7t64 libgstreamer-plugins-bad1.0-0 libflite1 "
                         "libavif16 libmanette-0.2-0 libx264-165 libwoff1 libopus0 libhyphen0 libenchant-2-2 "
                         "libsecret-1-0 gstreamer1.0-libav",
    "media and documents": "ffmpeg imagemagick poppler-utils ghostscript qpdf pandoc tesseract-ocr "
                           "libimage-exiftool-perl libreoffice-writer-nogui libreoffice-calc-nogui "
                           "libreoffice-impress-nogui texlive-latex-recommended texlive-latex-extra "
                           "texlive-fonts-recommended texlive-xetex latexmk graphviz",
    "fonts (screenshots)": "fonts-noto-core fonts-noto-color-emoji fonts-noto-cjk fonts-dejavu-core fonts-liberation",
    "database clients": "postgresql-client redis-tools default-mysql-client sqlite-utils",
    "more languages": "default-jdk-headless maven ruby-full php-cli dotnet-sdk-10.0 elixir erlang lua5.4 nasm",
    "debugging and editors' language servers": "valgrind clangd clang-format clang-tidy gopls",
    "virtual machines": "qemu-system-x86 qemu-utils",
    "modern command line": "just hyperfine git-delta bat fzf du-dust sd xh shfmt sccache entr parallel pv socat "
                           "miller jc gitleaks mkcert age inotify-tools yq",
}
PROFILES = ("full", "minimal", "off")


def base_packages(profile="full"):
    """The profile's packages as one list of Debian names, in order, no duplicates."""
    groups = {"full": [MINIMAL_PACKAGES, FULL_PACKAGES], "minimal": [MINIMAL_PACKAGES]}.get(profile, [])
    out = []
    for g in groups:
        for names in g.values():
            out += [n for n in names.split() if n not in out]
    return out


# binaries install.sh needs -> package that provides them, per family
TOOL_PACKAGES = {
    "setpriv": {"debian": "util-linux", "arch": "util-linux"},
    "ssh-keygen": {"debian": "openssh-client", "arch": "openssh"},
    "sshd": {"debian": "openssh-server", "arch": "openssh"},
    "useradd": {"debian": "passwd", "arch": "shadow"},
    "groupadd": {"debian": "passwd", "arch": "shadow"},
    "usermod": {"debian": "passwd", "arch": "shadow"},
    "gpasswd": {"debian": "passwd", "arch": "shadow"},
    "loginctl": {"debian": "systemd", "arch": "systemd"},
    "du": {"debian": "coreutils", "arch": "coreutils"},
    "ss": {"debian": "iproute2", "arch": "iproute2"},
    "ip": {"debian": "iproute2", "arch": "iproute2"},
    "pkill": {"debian": "procps", "arch": "procps-ng"},
    "flock": {"debian": "util-linux", "arch": "util-linux"},
    "ionice": {"debian": "util-linux", "arch": "util-linux"},
    "tailscale": {"debian": "tailscale", "arch": "tailscale"},
    "smartctl": {"debian": "smartmontools", "arch": "smartmontools"},
    "checkupdates": {"arch": "pacman-contrib"},
}
REQUIRED_TOOLS = ("setpriv", "ssh-keygen", "useradd", "groupadd", "usermod", "gpasswd", "loginctl",
                  "du", "ss", "ip", "pkill", "sshd")
OPTIONAL_TOOLS = {"tailscale": "signup identity and the default WEB_BIND",
                  "smartctl": "disk health in the weekly report",
                  "checkupdates": "pending-update count in the weekly report (Arch has no auto-updates)",
                  "ionice": "lower IO priority for background jobs"}


class Unsupported(Exception):
    pass


# ---------------------------------------------------------------- detection

def os_release(path=OS_RELEASE):
    out = {}
    try:
        with open(path) as f:
            for line in f:
                k, sep, v = line.strip().partition("=")
                if sep and re.fullmatch(r"[A-Z_][A-Z0-9_]*", k):
                    try:
                        v = shlex.split(v)[0] if v else ""
                    except (ValueError, IndexError):
                        pass
                    out[k] = v
    except OSError:
        pass
    return out


def family(osr=None):
    """'debian' | 'arch' | 'nixos' | 'unknown', from ID first, then ID_LIKE."""
    osr = os_release() if osr is None else osr
    ids = [osr.get("ID", "").lower()] + osr.get("ID_LIKE", "").lower().split()
    for i in ids:
        if i in DEBIAN_IDS:
            return "debian"
        if i in ARCH_IDS:
            return "arch"
        if i in NIXOS_IDS:
            return "nixos"
    return "unknown"


_FAMILY = None


def current():
    global _FAMILY
    if _FAMILY is None:
        _FAMILY = family()
    return _FAMILY


def pretty_name(osr=None):
    osr = os_release() if osr is None else osr
    return osr.get("PRETTY_NAME") or osr.get("NAME") or osr.get("ID") or "unknown Linux"


def package_manager(fam=None):
    return {"debian": "apt-get", "arch": "pacman"}.get(fam or current())


def _unsupported(fam, what):
    osr = os_release()
    if (fam or current()) == "nixos":
        return Unsupported(f"can't {what} on NixOS: system packages come from the machine's NixOS "
                           "configuration. Add them to environment.systemPackages there and rebuild.")
    return Unsupported(f"don't know how to {what} on {pretty_name(osr)} (ID={osr.get('ID', '?')}, "
                       f"ID_LIKE={osr.get('ID_LIKE', '')}). Supported: Debian/Ubuntu (apt) and "
                       "Arch (pacman). Install packages yourself with your package manager.")


# ---------------------------------------------------------------- names

def native_name(name, fam=None):
    """Translate a Debian package name (what TOOLS_APT and old `apt NAME` lines use) for this distro."""
    if (fam or current()) == "arch":
        return DEB_TO_ARCH.get(name, name)
    return name


def native_names(names, fam=None):
    out = []
    for n in names:
        n = native_name(n, fam)
        if n and n not in out:
            out.append(n)
    return out


def install_command(pkgs, fam=None):
    """Human-readable install command (for messages), or None on an unknown distro."""
    fam = fam or current()
    pkgs = native_names(pkgs, fam)
    if fam == "debian":
        return "sudo apt-get install --no-install-recommends " + " ".join(pkgs)
    if fam == "arch":
        return "sudo pacman -S --needed " + " ".join(pkgs)
    return None


# ---------------------------------------------------------------- package operations (root)

def _run(cmd, dry, env=None, check=True):
    if dry:
        print("    would run: " + " ".join(cmd))
        return 0
    return subprocess.run(cmd, check=check, env=env).returncode


def sync_db_age_days():
    """Age of the oldest pacman sync database in days, or None if there are none."""
    dbs = glob.glob(os.path.join(PACMAN_SYNC, "*.db"))
    if not dbs:
        return None
    return (time.time() - min(os.path.getmtime(p) for p in dbs)) / 86400


APT_LISTS = "/var/lib/apt/lists"
APT_LOCK_WAIT = 300   # seconds refresh_lists waits for whoever holds the package lists (apt-daily, cloud-init)
APT_LOCK_PAUSE = 10


def refresh_lists(dry=False, fam=None, lists=APT_LISTS, wait=APT_LOCK_WAIT, pause=APT_LOCK_PAUSE):
    """Debian/Ubuntu: `apt-get update` (the package lists only; nothing is upgraded) when no list is from the
    last day; a fresh image's lists can be missing or stale, and then about half of the full profile is "not
    available". Right after a cloud VM boots, apt-daily or cloud-init often hold the lists lock, and
    `apt-get update` doesn't wait for it (DPkg::Lock::Timeout only covers dpkg's lock), so a lock failure is
    retried for up to `wait` seconds. Returns True when the lists are fresh (or nothing was needed)."""
    if (fam or current()) != "debian" or not os.path.isdir(lists):
        return True
    day_ago = time.time() - 86400
    if any(os.path.getmtime(p) > day_ago for p in glob.glob(os.path.join(lists, "*_Packages"))):
        return True
    cmd = ["apt-get", "update", "-qq"]
    if dry:
        print("    would run: " + " ".join(cmd))
        return True
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", LC_ALL="C")  # C: the lock message is matched
    deadline = time.monotonic() + wait
    told = False
    while True:
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if r.returncode == 0:
            sys.stdout.write(r.stdout)
            sys.stderr.write(r.stderr)
            return True
        locked = "Could not get lock" in r.stderr or "Unable to lock" in r.stderr
        if not locked or time.monotonic() + pause > deadline:
            sys.stdout.write(r.stdout)
            sys.stderr.write(r.stderr)
            return False
        if not told:
            print("    the package lists are busy (the system's own update is running): waiting for it", flush=True)
            told = True
        time.sleep(pause)


def available(pkgs, fam=None):
    """The subset of pkgs (native names) the package manager knows; prints why others are skipped."""
    fam = fam or current()
    ok = []
    if fam == "debian":
        for p in pkgs:
            r = subprocess.run(["apt-cache", "show", "--no-all-versions", p],
                               capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip():
                ok.append(p)
            else:
                print(f"    skipping {p}: not available in apt", file=sys.stderr)
        return ok
    if fam == "arch":
        if not shutil.which("pacman"):
            raise _unsupported(fam, "look up packages (pacman not found)")
        for p in pkgs:
            r = subprocess.run(["pacman", "-Si", "--", p], capture_output=True, text=True)
            if r.returncode != 0:   # a group (e.g. xorg) is fine too
                r = subprocess.run(["pacman", "-Sg", "--", p], capture_output=True, text=True)
            if r.returncode == 0 and r.stdout.strip():
                ok.append(p)
            else:
                print(f"    skipping {p}: not in the pacman repos (AUR packages are not installed by "
                      "sharedbox; an admin can build one with yay as their own user)", file=sys.stderr)
        return ok
    raise _unsupported(fam, "look up packages")


def installed_set(fam=None):
    """Names of every installed package (for a before/after diff), or an empty set if it can't tell."""
    fam = fam or current()
    cmd = (["dpkg-query", "-W", "-f=${Package}\n"] if fam == "debian" else ["pacman", "-Qq"] if fam == "arch" else None)
    if not cmd:
        return set()
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {ln.strip() for ln in r.stdout.splitlines() if ln.strip()}


SYSTEMD_UNIT_RE = re.compile(r"/systemd/system/([^/]+\.(?:service|socket|timer|path))$")


def system_units(pkgs, fam=None):
    """systemd system units (service/socket/timer/path) shipped by these installed packages."""
    fam = fam or current()
    units = []
    for p in pkgs:
        cmd = ["dpkg", "-L", p] if fam == "debian" else ["pacman", "-Qlq", "--", p] if fam == "arch" else None
        if not cmd:
            break
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        except (OSError, subprocess.TimeoutExpired):
            continue
        for ln in r.stdout.splitlines():
            m = SYSTEMD_UNIT_RE.search(ln.strip())
            if m and "@." not in m.group(1) and m.group(1) not in units:  # templates can't run by themselves
                units.append(m.group(1))
    return units


def describe(pkgs, fam=None):
    """{name: one-line summary} from the package manager, for the request reviewer. Missing ones are left out."""
    fam = fam or current()
    out = {}
    for p in pkgs:
        cmd = (["apt-cache", "show", "--no-all-versions", p] if fam == "debian" else
               ["pacman", "-Si", "--", p] if fam == "arch" else None)
        if not cmd:
            break
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=dict(os.environ, LC_ALL="C"))
        except (OSError, subprocess.TimeoutExpired):
            continue
        m = re.search(r"^(?:Description(?:-en)?|Description)\s*:\s*(.+)$", r.stdout, re.M)
        if m:
            out[p] = m.group(1).strip()[:200]
    return out


def install(pkgs, dry=False, fam=None):
    """Install packages by native name. Never upgrades the whole system, never refreshes the
    pacman sync database (no -Sy). Raises Unsupported on an unknown distro."""
    fam = fam or current()
    if fam == "debian":
        pkgs = available(pkgs, fam)
        if not pkgs:
            return
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
        cmd = ["apt-get", "install", "-y", "--no-install-recommends", "-o", "DPkg::Lock::Timeout=300",
               "-o", "Dpkg::Options::=--force-confold"]
        if _run(cmd + pkgs, dry, env=env, check=len(pkgs) == 1) == 0 or dry:
            return
        # one held or broken package fails the whole transaction: install the rest one by one
        failed = [p for p in pkgs if _run(cmd + [p], False, env=env, check=False) != 0]
        if failed:
            raise subprocess.CalledProcessError(100, cmd + failed)
        return
    if fam != "arch":
        raise _unsupported(fam, "install packages")
    age = sync_db_age_days()
    if age is None:
        print("    warning: pacman has no sync database yet, so nothing can be installed. sharedbox "
              "never runs `pacman -Sy` by itself (partial upgrades break Arch): run a full "
              "`sudo pacman -Syu`, then retry", file=sys.stderr)
        return
    if age > SYNC_DB_OLD_DAYS:
        print(f"    warning: the pacman sync database is {age:.0f} days old; mirrors may no longer have "
              "those versions. If downloads fail, run a full `sudo pacman -Syu` (sharedbox never runs "
              "-Sy alone), then retry", file=sys.stderr)
    pkgs = available(pkgs, fam)
    if not pkgs:
        return
    if os.path.exists(PACMAN_LOCK) and not dry:
        print(f"    warning: pacman is busy ({PACMAN_LOCK} exists); skipping {' '.join(pkgs)}. "
              "Retry when the other pacman/yay run is done", file=sys.stderr)
        return
    base = ["pacman", "-S", "--needed", "--noconfirm"]
    if _run(base + ["--"] + pkgs, dry, check=False) == 0 or dry:
        return
    # one conflict or a stale mirror fails the whole transaction; retry one by one
    failed = [p for p in pkgs if _run(base + ["--", p], False, check=False) != 0]
    if failed:
        print(f"    warning: pacman could not install: {' '.join(failed)}. A conflict (answer it by "
              f"hand: sudo pacman -S {' '.join(failed)}) or a stale sync database (run a full "
              "`sudo pacman -Syu` first) are the usual causes", file=sys.stderr)


# package names a friend may ask for (`box request install`): Debian and Arch rules, never starting with "-"
PKG_NAME_RE = re.compile(r"[a-z0-9][a-z0-9@._+-]{0,99}")


def installed(pkg, fam=None):
    """Is this package (native name; on Arch also a group) installed now?"""
    fam = fam or current()
    if fam == "debian":
        r = subprocess.run(["dpkg-query", "-W", "-f=${Status}", pkg], capture_output=True, text=True)
        return r.returncode == 0 and r.stdout.strip().endswith(" installed")
    if fam == "arch":
        return any(subprocess.run(q, capture_output=True).returncode == 0
                   for q in (["pacman", "-Q", "--", pkg], ["pacman", "-Qg", "--", pkg]))
    raise _unsupported(fam, "look up packages")


def parse_apt_simulation(out):
    """Package names `apt-get -s install` would install or upgrade ("Inst NAME ..." lines)."""
    return [m.group(1) for m in re.finditer(r"^Inst (\S+)", out, re.M)]


def simulate_install(pkgs, fam=None, timeout=180):
    """(ok, packages it would install incl. dependencies, error text). Changes nothing; no -Sy on Arch."""
    fam = fam or current()
    if fam == "debian":
        cmd = ["apt-get", "-s", "install", "--no-install-recommends"] + list(pkgs)
        parse = parse_apt_simulation
    elif fam == "arch":
        cmd = ["pacman", "-Sp", "--needed", "--print-format", "%n", "--"] + list(pkgs)
        parse = lambda out: [ln.strip() for ln in out.splitlines() if ln.strip() and " " not in ln.strip()]  # noqa: E731
    else:
        raise _unsupported(fam, "look up packages")
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env=dict(os.environ, LC_ALL="C"))
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, [], str(e)
    if r.returncode != 0:
        err = [ln for ln in (r.stderr or r.stdout).splitlines() if ln.strip()]
        return False, [], (err[-1] if err else f"exit {r.returncode}")[:300]
    return True, parse(r.stdout), ""


def remove(pkgs, fam=None):
    fam = fam or current()
    if fam == "debian":
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
        return _run(["apt-get", "remove", "-y"] + list(pkgs), False, env=env, check=False)
    if fam == "arch":
        return _run(["pacman", "-R", "--noconfirm", "--"] + list(pkgs), False, check=False)
    raise _unsupported(fam, "remove packages")


CLOUDFLARE_KEY_URL = "https://pkg.cloudflare.com/cloudflare-main.gpg"
CLOUDFLARE_KEYRING = "/usr/share/keyrings/cloudflare-main.gpg"
CLOUDFLARE_LIST = "/etc/apt/sources.list.d/cloudflared.list"
CLOUDFLARE_REPO = f"deb [signed-by={CLOUDFLARE_KEYRING}] https://pkg.cloudflare.com/cloudflared any main\n"


def install_cloudflared(dry=False, fam=None):
    """cloudflared (Cloudflare Tunnel's connector), from Cloudflare's own apt repo on Debian/Ubuntu (signed by
    its key, pinned to that repo with signed-by) or the Arch repos (`pacman -S --needed`). No-op if present."""
    fam = fam or current()
    if shutil.which("cloudflared"):
        return
    if fam == "arch":
        install(["cloudflared"], dry=dry, fam=fam)
    elif fam == "debian":
        if dry:
            print(f"    would add the Cloudflare apt repo ({CLOUDFLARE_LIST}) and install cloudflared")
            return
        import urllib.request
        # pkg.cloudflare.com answers Python's default "Python-urllib" User-Agent with 403
        req = urllib.request.Request(CLOUDFLARE_KEY_URL, headers={"User-Agent": "sharedbox"})
        with urllib.request.urlopen(req, timeout=30) as r:
            key = r.read(1 << 20)
        if not key or len(key) >= 1 << 20:
            raise RuntimeError(f"unexpected signing key from {CLOUDFLARE_KEY_URL}")
        os.makedirs(os.path.dirname(CLOUDFLARE_KEYRING), mode=0o755, exist_ok=True)
        for path, data, mode in ((CLOUDFLARE_KEYRING, key, "wb"), (CLOUDFLARE_LIST, CLOUDFLARE_REPO, "w")):
            with open(path + ".tmp", mode) as f:
                f.write(data)
            os.chmod(path + ".tmp", 0o644)
            os.replace(path + ".tmp", path)
        env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
        # refresh only Cloudflare's list, not every repo on the box
        _run(["apt-get", "update", "-o", f"Dir::Etc::sourcelist={CLOUDFLARE_LIST}",
              "-o", "Dir::Etc::sourceparts=-", "-o", "APT::Get::List-Cleanup=0"], False, env=env)
        install(["cloudflared"], fam=fam)
    else:
        raise _unsupported(fam, "install cloudflared")
    if not dry and not shutil.which("cloudflared"):
        raise RuntimeError("cloudflared didn't install; see the messages above")


# Third-party packages that friends' requests may install automatically, each from its vendor's official apt repo,
# pinned to that repo with signed-by and checked against the vendor key's fingerprint before it is trusted.
VETTED = {
    "google-chrome-stable": {
        "key_url": "https://dl.google.com/linux/linux_signing_key.pub",
        "fingerprints": ["EB4C1BFD4F042F6DDDCCEC917721F63BD38B4796"],  # Google Inc. (Linux Packages Signing Authority)
        "keyring": "/etc/apt/keyrings/google-chrome.gpg",
        "list": "/etc/apt/sources.list.d/google-chrome.list",
        "repo": "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ "
                "stable main\n",
        "arch": "amd64",
    },
}


def _key_fingerprints(armored):
    """Primary-key fingerprints in an (armored) OpenPGP key, via gpg --show-keys (reads nothing else)."""
    r = subprocess.run(["gpg", "--batch", "--with-colons", "--show-keys"], input=armored, capture_output=True,
                       timeout=30)
    out, fps, want = r.stdout.decode(errors="replace").splitlines(), [], False
    for ln in out:
        f = ln.split(":")
        if f[0] == "pub":
            want = True
        elif f[0] == "fpr" and want:
            fps.append(f[9].upper())
            want = False
    return fps


def ensure_vetted_source(pkg, fam=None):
    """Add pkg's vendor repo if it's in VETTED and not set up yet. True if the package can now be looked up."""
    fam = fam or current()
    v = VETTED.get(pkg)
    if not v or fam != "debian":
        return False
    if os.path.exists(v["list"]) or any(os.path.exists(v["list"].rsplit(".", 1)[0] + x) for x in (".sources",)):
        return True
    arch = subprocess.run(["dpkg", "--print-architecture"], capture_output=True, text=True).stdout.strip()
    if v.get("arch") and arch != v["arch"]:
        return False
    import urllib.request
    req = urllib.request.Request(v["key_url"], headers={"User-Agent": "sharedbox"})
    with urllib.request.urlopen(req, timeout=30) as r:
        key = r.read(1 << 20)
    if not set(_key_fingerprints(key)) & set(v["fingerprints"]):
        raise RuntimeError(f"{pkg}: the vendor's signing key didn't match the pinned fingerprint; not adding it")
    dearm = subprocess.run(["gpg", "--batch", "--dearmor"], input=key, capture_output=True, timeout=30)
    if dearm.returncode != 0 or not dearm.stdout:
        raise RuntimeError(f"{pkg}: couldn't read the vendor's signing key")
    os.makedirs(os.path.dirname(v["keyring"]), mode=0o755, exist_ok=True)
    for path, data, mode in ((v["keyring"], dearm.stdout, "wb"), (v["list"], v["repo"], "w")):
        with open(path + ".tmp", mode) as f:
            f.write(data)
        os.chmod(path + ".tmp", 0o644)
        os.replace(path + ".tmp", path)
    env = dict(os.environ, DEBIAN_FRONTEND="noninteractive", NEEDRESTART_MODE="l")
    _run(["apt-get", "update", "-o", f"Dir::Etc::sourcelist={v['list']}",
          "-o", "Dir::Etc::sourceparts=-", "-o", "APT::Get::List-Cleanup=0"], False, env=env)
    return True


# ---------------------------------------------------------------- read-only checks (audit, health)

def _capture(cmd, timeout=120, stderr=False):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout + (r.stderr if stderr else "")
    except (OSError, subprocess.TimeoutExpired):
        return -1, ""


def parse_dpkg_verify(out):
    """Paths whose content (md5) differs from the package; conffiles excluded."""
    bad = []
    for line in out.splitlines():
        m = re.match(r"^(\S{9})\s+(c?)\s*(/\S.*)$", line)
        if not m or m.group(2) == "c" or "5" not in m.group(1):
            continue
        bad.append(m.group(3))
    return bad


def parse_pacman_qkk(out):
    """[(path, pkg)] whose checksum differs from the package. pacman skips backup (config) files'
    checksums, like dpkg skips conffiles."""
    bad = []
    for line in out.splitlines():
        m = re.match(r"^warning: (\S+): (/.*?) \((?:SHA256|MD5) checksum mismatch\)$", line.strip())
        if m:
            bad.append((m.group(2), m.group(1)))
    return bad


def verify_packages(fam=None, timeout=900):
    """[(path, pkg_or_None)] of system files whose content differs from their package, or None if
    this distro can't check."""
    fam = fam or current()
    if fam == "debian":
        rc, out = _capture(["dpkg", "--verify"], timeout=timeout)
        return [(p, None) for p in parse_dpkg_verify(out)]
    if fam == "arch":
        rc, out = _capture(["pacman", "-Qkk"], timeout=timeout, stderr=True)   # warnings go to stderr
        return parse_pacman_qkk(out)
    return None


def parse_checkupdates(out):
    """'name 1.0-1 -> 1.1-1' lines -> [name]"""
    return [m.group(1) for m in re.finditer(r"^(\S+) \S+ -> \S+", out, re.M)]


def pending_updates(fam=None, timeout=180):
    """{'supported': bool, 'security': [...] or None, 'all': [...] or None, 'error': str or None}.
    Debian: security updates from a simulated upgrade. Arch: every pending update via checkupdates
    (pacman-contrib), which syncs a private copy of the database and never touches the real one."""
    fam = fam or current()
    if fam == "debian":
        rc, out = _capture(["apt-get", "-s", "-o", "Debug::NoLocking=1", "upgrade"], timeout=timeout)
        sec = sorted({m.group(1) for m in re.finditer(r"^Inst (\S+) .*-security", out, re.M)})
        return {"supported": True, "security": sec, "all": None, "error": None}
    if fam == "arch":
        if not shutil.which("checkupdates"):
            return {"supported": False, "security": None, "all": None,
                    "error": "checkupdates not installed (pacman -S --needed pacman-contrib)"}
        rc, out = _capture(["checkupdates"], timeout=timeout)
        if rc == 2 or (rc == 0 and not out.strip()):     # 2 = no updates
            return {"supported": True, "security": None, "all": [], "error": None}
        if rc != 0:
            return {"supported": True, "security": None, "all": None,
                    "error": f"checkupdates failed (exit {rc}); offline or mirror problem?"}
        return {"supported": True, "security": None, "all": sorted(set(parse_checkupdates(out))),
                "error": None}
    return {"supported": False, "security": None, "all": None, "error": f"unsupported distro ({fam})"}


def reboot_required(fam=None, release=None, modules_dir="/usr/lib/modules"):
    """Days since a reboot became necessary (0.0 if unknown), or None if no reboot is needed.
    Debian: /var/run/reboot-required. Arch: the running kernel's module directory is gone, which
    is what a kernel upgrade does (pacman removes the old /usr/lib/modules/<release>)."""
    fam = fam or current()
    if fam == "nixos":
        return nixos_reboot_required()
    if fam == "debian":
        if os.path.exists("/var/run/reboot-required"):
            return (time.time() - os.path.getmtime("/var/run/reboot-required")) / 86400
        return None
    if fam == "arch":
        release = release or os.uname().release
        if os.path.isdir(os.path.join(modules_dir, release)):
            return None
        try:
            newest = max(os.path.getmtime(p) for p in glob.glob(os.path.join(modules_dir, "*")))
            return max(0.0, (time.time() - newest) / 86400)
        except ValueError:   # no module dirs at all: not a normal Arch kernel setup
            return None
    return None


def nixos_reboot_required(booted=NIXOS_BOOTED, profile=NIXOS_PROFILE):
    """NixOS: a reboot is needed when the system profile (what the next boot runs) has a different
    kernel, initrd or kernel modules than the running system. Days since the profile changed."""
    def target(base, part):
        try:
            return os.path.realpath(os.path.join(base, part))
        except OSError:
            return None
    if not os.path.exists(booted) or not os.path.exists(profile):
        return None
    if all(target(booted, p) == target(profile, p) for p in ("kernel", "initrd", "kernel-modules")):
        return None
    try:
        return max(0.0, (time.time() - os.lstat(profile).st_mtime) / 86400)
    except OSError:
        return 0.0


def parse_apt_history(text, since):
    ups, cur_ok = [], False
    for l in text.splitlines():
        if l.startswith("Start-Date:"):
            try:
                cur_ok = time.mktime(time.strptime(l.split(": ", 1)[1].strip(), "%Y-%m-%d  %H:%M:%S")) >= since
            except ValueError:
                cur_ok = False
        elif cur_ok and l.startswith(("Upgrade:", "Install:")):
            ups += re.findall(r"(\S+?):\S+ \(", l)
    return sorted(set(ups))


def _pacman_ts(s):
    from datetime import datetime
    try:
        d = datetime.fromisoformat(s)              # 2024-05-01T10:22:33+0200
        return d.timestamp()
    except ValueError:
        pass
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d %H:%M"))   # pacman < 5.2
    except ValueError:
        return None


def parse_pacman_log(text, since):
    ups = set()
    for m in re.finditer(r"^\[([^\]]+)\] \[ALPM\] (?:upgraded|installed) (\S+) \(", text, re.M):
        ts = _pacman_ts(m.group(1))
        if ts is not None and ts >= since:
            ups.add(m.group(2))
    return sorted(ups)


def package_history(since, fam=None):
    """Packages installed or upgraded since `since` (epoch), sorted."""
    if (fam or current()) == "nixos":
        return []          # no package log: the configuration's history is in its git repo
    fam = "arch" if (fam or current()) == "arch" else "debian"   # unknown: apt's log, as before
    path = PACMAN_LOG if fam == "arch" else APT_HISTORY
    try:
        with open(path, errors="replace") as f:
            text = f.read()
    except OSError:
        return []
    return parse_apt_history(text, since) if fam == "debian" else parse_pacman_log(text, since)


def auto_updates(fam=None):
    """{'enabled': True/False/None, 'how': text, 'fix': text}. None = not applicable here."""
    fam = fam or current()
    if fam == "debian":
        try:
            with open("/etc/apt/apt.conf.d/20auto-upgrades") as f:
                uu = f.read()
        except OSError:
            uu = ""
        on = 'Unattended-Upgrade "1"' in uu
        return {"enabled": on, "how": "unattended-upgrades",
                "fix": "" if on else "dpkg-reconfigure -plow unattended-upgrades"}
    if fam == "nixos":
        on = os.path.exists("/etc/systemd/system/timers.target.wants/nixos-upgrade.timer")
        return {"enabled": on, "how": "NixOS updates from the machine's configuration",
                "fix": "" if on else "deploy updates from the machine's NixOS configuration"}
    if fam == "arch":
        return {"enabled": None, "how": "manual on Arch (sharedbox does not auto-upgrade)",
                "fix": "read https://archlinux.org/news, then run sudo pacman -Syu; reboot if the kernel changed"}
    return {"enabled": None, "how": "unknown", "fix": ""}


def sshd_unit():
    """'ssh' on Debian/Ubuntu, 'sshd' on Arch, NixOS (and most others)."""
    if current() == "nixos":
        return "sshd"
    for u in ("ssh", "sshd"):
        if os.path.exists(f"/usr/lib/systemd/system/{u}.service") or \
                os.path.exists(f"/lib/systemd/system/{u}.service"):
            return u
    return "ssh" if current() == "debian" else "sshd"


def sshd_reads_dropins(config="/etc/ssh/sshd_config"):
    """True if sshd_config Includes sshd_config.d (Debian/Ubuntu do; Arch's default may not)."""
    try:
        with open(config) as f:
            txt = f.read()
    except OSError:
        return None
    return bool(re.search(r"^\s*Include\s+\S*sshd_config\.d/", txt, re.M | re.I))


# ---------------------------------------------------------------- CLI for install.sh

def _cli_shell():
    osr = os_release()
    fam = family(osr)
    print(f"DISTRO_FAMILY={shlex.quote(fam)}")
    print(f"DISTRO_NAME={shlex.quote(pretty_name(osr))}")
    print(f"PKG_MGR={shlex.quote(package_manager(fam) or '')}")


def _cli_preflight():
    osr = os_release()
    fam = family(osr)
    pm = {"debian": "apt-get (install only, never a full upgrade)",
          "arch": "pacman -S --needed (never -Sy alone; no AUR, no automatic upgrades)",
          "nixos": "none: system packages come from the NixOS configuration"}.get(
        fam, "none: package installs will fail with an error; install them yourself")
    print(f"    distro: {pretty_name(osr)} (family: {fam})")
    print(f"    package manager: {pm}")
    missing = [t for t in REQUIRED_TOOLS if not shutil.which(t)]
    optional = [t for t in OPTIONAL_TOOLS
                if (t != "checkupdates" or fam == "arch") and not shutil.which(t)]
    for label, tools in (("missing required tool", missing), ("missing optional tool", optional)):
        for t in tools:
            pkg = TOOL_PACKAGES.get(t, {}).get(fam)
            # Debian/Ubuntu's archives have no tailscale package: Tailscale's own script adds its repository
            cmd = ("curl -fsSL https://tailscale.com/install.sh | sh" if t == "tailscale" and fam == "debian"
                   else install_command([pkg], fam) if pkg else None)
            why = f" ({OPTIONAL_TOOLS[t]})" if t in OPTIONAL_TOOLS else ""
            print(f"    {label}: {t}{why}" + (f"   install: {cmd}" if cmd else ""))
    if fam == "arch":
        age = sync_db_age_days()
        if age is None:
            print("    pacman sync database missing: run a full `sudo pacman -Syu` before installing tools")
        elif age > SYNC_DB_OLD_DAYS:
            print(f"    pacman sync database is {age:.0f} days old: consider a full `sudo pacman -Syu` first")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "preflight"
    if cmd == "shell":
        _cli_shell()
    elif cmd == "preflight":
        _cli_preflight()
    elif cmd == "refresh-lists":
        sys.exit(0 if refresh_lists(dry="--dry-run" in sys.argv[2:]) else 1)
    else:
        sys.exit(f"usage: {sys.argv[0]} shell|preflight|refresh-lists [--dry-run]")
