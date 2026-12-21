{ config, lib, pkgs, ... }:
# What coding agents and the people using them expect from a Linux machine (docs/nixos.md 3.6).
let
  tcfg = config.services.treehouse;
  cfg = tcfg.devbox;
in
{
  options.services.treehouse.devbox.enable =
    lib.mkEnableOption "the libraries prebuilt tools need (nix-ld), Docker and the usual toolchain" // { default = true; };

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

    environment.systemPackages = with pkgs; [
      git gh git-lfs tmux curl wget unzip zip p7zip rsync htop btop iotop lsof strace pciutils usbutils
      nodejs_24 pnpm bun uv pipx go rustup jdk25 gcc gnumake cmake pkg-config clang
      ripgrep fd jq yq-go sqlite duckdb tree bat file which gnused gawk
      ffmpeg imagemagick xvfb-run chromium
      biome oxlint ruff ast-grep actionlint typos
      nvme-cli efibootmgr dmidecode lm_sensors sysstat
    ];
    environment.variables.EDITOR = lib.mkDefault "nano";
    programs.tmux.enable = true;

    virtualisation.docker = {
      enable = lib.mkDefault true;
      autoPrune.enable = true;
    };
  };
}
