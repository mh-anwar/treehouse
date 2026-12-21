{ config, lib, pkgs, ... }:
# What coding agents and the people using them expect from a Linux machine (docs/nixos.md 3.6).
let
  tcfg = config.services.treehouse;
  cfg = tcfg.devbox;
  # envfs answers /usr/bin/NAME and /bin/NAME from the caller's PATH, then from this folder: a fixed path (the
  # /usr/bin mount never changes between versions) rebuilt at every activation, setuid wrappers first.
  fallbackDir = "/run/treehouse-bin";
in
{
  options.services.treehouse.devbox.enable =
    lib.mkEnableOption "nix-ld, envfs, Docker and the usual toolchain" // { default = true; };

  config = lib.mkIf (tcfg.enable && cfg.enable) {
    # Downloaded binaries (agents' native binaries, T3, node, uv's Pythons, rustup toolchains, Playwright's
    # Chromium, npm/pip packages with native parts) expect a normal loader and libraries.
    programs.nix-ld = {
      enable = true;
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

    # #!/bin/bash, #!/usr/bin/python3 and treehouse's fixed PATH resolve
    services.envfs.enable = true;
    fileSystems."/usr/bin".options = lib.mkForce [ "bind-mount=/bin" "fallback-path=${fallbackDir}" "nofail" ];
    system.activationScripts.treehouseBin = {
      deps = [ "specialfs" ];
      text = ''
        tmp=${fallbackDir}.new
        rm -rf "$tmp"; mkdir -p "$tmp"
        for n in ${lib.concatStringsSep " " (lib.attrNames config.security.wrappers)}; do
          ln -s "/run/wrappers/bin/$n" "$tmp/$n"
        done
        for f in ${config.system.path}/bin/* ${config.system.path}/sbin/*; do
          n=''${f##*/}
          [ -e "$tmp/$n" ] || [ -L "$tmp/$n" ] || ln -s "/run/current-system/sw/bin/$n" "$tmp/$n"
        done
        ln -sfn ${config.environment.usrbinenv} "$tmp/env"
        ln -sfn ${config.environment.binsh} "$tmp/sh"
        rm -rf ${fallbackDir}.old; if [ -d ${fallbackDir} ]; then mv ${fallbackDir} ${fallbackDir}.old; fi
        mv "$tmp" ${fallbackDir}; rm -rf ${fallbackDir}.old
      '';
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
