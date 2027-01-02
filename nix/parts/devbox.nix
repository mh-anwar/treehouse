{ config, lib, pkgs, ... }:
# What coding agents and the people using them expect from a Linux machine (docs/nixos.md 3.6).
let
  tcfg = config.services.treehouse;
  cfg = tcfg.devbox;
  minimal = [
    "git" "gh" "git-lfs" "tmux" "curl" "wget" "rsync" "tree" "file" "lsof" "strace" "gdb" "bc" "jq" "ripgrep" "fd"
    "unzip" "zip" "_7zz" "p7zip" "xz" "zstd" "htop" "btop" "iotop" "sqlite" "shellcheck" "patchelf" "dnsutils" "netcat-openbsd" "acl"
    "gcc" "gnumake" "pkg-config" "cmake" "ninja" "clang" "mold" "lld" "ccache" "protobuf"
    "python3" "pipx" "uv" "nodejs_24" "pnpm" "bun" "go" "rustup" "passt" "bubblewrap" "which" "gnused" "gawk" "pciutils" "usbutils"
    "nvme-cli" "efibootmgr" "dmidecode" "lm_sensors" "sysstat" "xvfb-run" "xorg-server" "chromium" "unixtools.xxd" "prettier"
    "biome" "oxlint" "ruff" "ast-grep" "actionlint" "typos" "duckdb" "yq-go"
  ];
  # Rootless Docker for accounts outside the docker group: nixpkgs' wrapper under the name Docker's setup looks for
  # (dockerd-rootless.sh), and Docker's own setup tool, which nixpkgs leaves out. The tool's unit starts
  # dockerd-rootless.sh from /run/current-system/sw/bin, so it follows every update. It tries iptables and rootlesskit
  # itself first (dockerd's wrapper brings its own), and here neither is on anyone's PATH.
  dockerRootless = let docker = config.virtualisation.docker.package; in pkgs.runCommand "docker-rootless" { } ''
    mkdir -p $out/bin
    substitute ${../rootless-docker.sh} $out/bin/dockerd-rootless.sh \
      --replace-fail '#!/bin/bash' '#!${pkgs.runtimeShell}' --replace-fail @real@ ${docker}/bin/dockerd-rootless
    chmod 0755 $out/bin/dockerd-rootless.sh
    tool=$out/bin/dockerd-rootless-setuptool.sh
    install -m 0755 ${docker.moby.src}/contrib/dockerd-rootless-setuptool.sh $tool
    substituteInPlace $tool --replace-fail 'PATH=$PATH:/sbin:/usr/sbin command -v iptables' \
      'PATH=$PATH:${pkgs.iptables}/bin command -v iptables' \
      --replace-fail 'if ! rootlesskit true' 'if ! ${pkgs.rootlesskit}/bin/rootlesskit true'
  '';
  full = [
    "ffmpeg" "imagemagick" "poppler-utils" "ghostscript" "qpdf" "pandoc" "tesseract" "exiftool" "libreoffice"
    "texliveMedium" "graphviz"
    "postgresql" "redis" "mariadb.client" "sqlite-utils"
    "jdk25" "maven" "ruby" "php" "dotnet-sdk_10" "elixir" "erlang" "lua5_4" "nasm"
    "valgrind" "clang-tools" "gopls" "qemu"
    "just" "hyperfine" "delta" "bat" "fzf" "dust" "sd" "xh" "shfmt" "sccache" "entr" "parallel" "pv" "socat"
    "miller" "jc" "gitleaks" "mkcert" "age" "inotify-tools"
    "android-tools"     # adb and fastboot, for phones; the SDK with its emulator is TOOLS_ANDROID
    "tigervnc" "jwm"    # `box screen` (lib/sbscreen.py): an X server without a display, and a small window manager
  ];
in
{
  options.services.treehouse.devbox = {
    enable = lib.mkEnableOption "the libraries prebuilt tools need (nix-ld), Docker and the usual toolchain" // { default = true; };
    profile = lib.mkOption {
      type = lib.types.enum [ "full" "minimal" ];
      default = "full";
      description = "full (~3 GB more: documents, media, more languages) or minimal.";
    };
  };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    # Downloaded binaries (agents' native binaries, T3, node, uv's Pythons, rustup toolchains, Playwright's
    # Chromium, npm/pip packages with native parts) expect a normal loader and libraries.
    programs.nix-ld = {
      libraries = with pkgs; [
        stdenv.cc.cc.lib zlib zstd bzip2 xz openssl curl libxml2 libxslt expat libffi ncurses readline
        sqlite util-linux icu glib libuuid attr acl libsodium libssh systemd dbus e2fsprogs keyutils
        krb5 nspr nss libgcc libGL libglvnd mesa libdrm libgbm libva vulkan-loader
        alsa-lib libpulseaudio pipewire cups at-spi2-atk at-spi2-core atk gtk3 gdk-pixbuf pango cairo
        harfbuzz fontconfig freetype libxkbcommon wayland
        libx11 libxcomposite libxdamage libxext libxfixes libxrandr libxcb libxrender libxtst libxi
        libxcursor libxscrnsaver libxshmfence libxinerama
        libnotify libsecret libappindicator-gtk3 libusb1 pciutils gmp mpfr libpng libjpeg libwebp libtiff giflib
      ];
    };

    # A name this nixpkgs doesn't have is skipped. Headers of system libraries aren't here: nix-shell -p.
    environment.systemPackages = map (n: lib.getAttrFromPath (lib.splitString "." n) pkgs)
      (lib.filter (n: lib.hasAttrByPath (lib.splitString "." n) pkgs) (minimal ++ lib.optionals (cfg.profile == "full") full))
      ++ lib.optional config.virtualisation.docker.enable dockerRootless
      # the system's python3 with what agents reach for to look at and change images; a virtual environment doesn't see them
      ++ lib.optional (cfg.profile == "full") (lib.hiPrio (pkgs.python3.withPackages (p: [ p.numpy p.pillow p.opencv4 ])));
    fonts.packages = lib.optionals (cfg.profile == "full") (with pkgs; [ noto-fonts noto-fonts-color-emoji noto-fonts-cjk-sans dejavu_fonts liberation_ttf ]);
    # Prebuilt Python wheels (numpy, torch), npm modules with native parts and the like look for libstdc++, zlib
    # and friends where a normal Linux has them: every account's programs (shells, `box serve`, T3 and what it
    # starts) get nix-ld's library folder. System services keep their own exact libraries.
    environment.variables.LD_LIBRARY_PATH = "/run/current-system/sw/share/nix-ld/lib";
    environment.variables.EDITOR = lib.mkDefault "nano";
    programs.tmux.enable = true;

    virtualisation.docker = {
      enable = lib.mkDefault true;
      autoPrune.enable = true;
      # one group for all containers, whose limit `sharedbox-tune apply` sets (DOCKER_MEMORY_MAX)
      daemon.settings.cgroup-parent = lib.mkDefault "containers.slice";
    };
    # A switch never restarts Docker: its containers (databases, dev servers) would stop. A new version or setting is
    # used from the next restart of the machine, which a new version asks for (sbdistro.nixos_reboot_required).
    systemd.services.docker = lib.mkIf config.virtualisation.docker.enable { restartIfChanged = false; };
    # Rootless Docker an account set up itself (dockerd-rootless-setuptool.sh above, or carried over from another
    # distro): its user unit runs /usr/bin/dockerd-rootless.sh, which resolves through envfs to nixpkgs'
    # wrapper (rootlesskit, slirp4netns, fuse-overlayfs on its PATH), and newuidmap/newgidmap must be the setuid
    # ones in /run/wrappers/bin, first in PATH even when the unit sets its own.
    systemd.user.services.docker = lib.mkIf (config.virtualisation.docker.enable && !config.virtualisation.docker.rootless.enable) {
      overrideStrategy = "asDropin";
      restartIfChanged = false;   # as system Docker above
      environment.PATH = lib.mkForce "/run/wrappers/bin:/usr/local/bin:/run/current-system/sw/bin:/usr/bin:/bin";
      # The network stays Docker's own choice, slirp4netns. pasta stalls for whoever opens a published port from another
      # machine: over Tailscale 1.4 MB took 1.4 s instead of 0.06 s, and in the test below a third never finished. What
      # containers fetch themselves isn't faster with it either.
    };
  };
}
