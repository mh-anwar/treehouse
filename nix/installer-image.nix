{ self, nixpkgs }:
{ config, lib, pkgs, modulesPath, ... }:
# The USB stick that turns an empty drive into a treehouse machine (docs/nixos.md 2.1): NixOS's own installer image
# with one program on the screen, treehouse-install. It holds what only treehouse builds (the rescue system, its
# code), so an install downloads the rest from NixOS's cache and compiles next to nothing.
let
  own = self.packages.${pkgs.stdenv.hostPlatform.system};
  install = pkgs.runCommand "treehouse-install" { nativeBuildInputs = [ pkgs.makeWrapper ]; buildInputs = [ pkgs.python3 ]; } ''
    install -Dm755 ${./tools/treehouse-install} $out/bin/treehouse-install
    patchShebangs $out/bin
    # the generated treehouse.nix is setup's own (one place decides what a new machine gets), the answers are checked by the
    # program that puts them on the stick, and the screens are the installed machine's
    wrapProgram $out/bin/treehouse-install --set TREEHOUSE_SETUP_SOURCE ${./tools/treehouse-setup} \
      --set TREEHOUSE_STICK_SOURCE ${./tools/treehouse-stick} --set TREEHOUSE_LIB ${own.treehouse}/lib/sharedbox \
      --set TREEHOUSE_ZONEINFO ${pkgs.tzdata}/share/zoneinfo \
      --prefix PATH : ${lib.makeBinPath (with pkgs; [ coreutils util-linux gptfdisk dosfstools e2fsprogs lvm2 mdadm
        systemd efibootmgr git curl openssh networkmanager tailscale nixos-install-tools nix iproute2 ])}
  '';
  # Room for the answers (treehouse-stick puts them there while it writes the stick): the image itself is the same for
  # everyone and holds no secret. The size is the format's, checked by treehouse-stick.
  noAnswers = pkgs.runCommand "treehouse-auto.json" { } ''
    printf '%-65536s' '{}' > $out
  '';
in
{
  imports = [ "${modulesPath}/installer/cd-dvd/installation-cd-minimal.nix" ];

  networking.hostName = "treehouse-usb";
  # The live system needs the same USB Wi-Fi support as the installation (parts/network.nix).
  hardware.enableRedistributableFirmware = true;
  boot.extraModprobeConfig = "options rtw88_core disable_lps_deep=y";
  image.baseName = lib.mkForce "treehouse-installer";
  isoImage.volumeID = "TREEHOUSE_USB";
  isoImage.contents = [ { source = noAnswers; target = "/treehouse-auto.json"; } ];
  isoImage.appendToMenuLabel = " (treehouse installer)";
  isoImage.squashfsCompression = "zstd -Xcompression-level 15";
  boot.loader.timeout = lib.mkForce 5;
  # driver messages would land in the middle of the questions
  boot.consoleLogLevel = lib.mkForce 3;

  nix.settings.experimental-features = [ "nix-command" "flakes" ];
  # Both install paths use --flake --no-channel-copy. Keep the locked source on the stick
  # through the registry below, skipping NixOS's second full-tree copy and channel setup at boot.
  system.installer.channel.enable = false;
  nix.registry.nixpkgs.flake = nixpkgs;
  system.extraDependencies = [ own.rescue own.treehouse own.setup ];

  # Signed in here and copied to the drive, so the new machine is reachable from its first start. Unencrypted, as the
  # rescue system reads it, and because a key held by this PC's security chip would be useless once the drive moves.
  services.tailscale = { enable = true; extraDaemonFlags = [ "--encrypt-state=false" "--hardware-attestation=false" ]; };

  # nobody can sign in over the network: the accounts of an installer image have no password
  services.openssh.enable = lib.mkForce false;

  environment.systemPackages = [ install ];
  services.getty.helpLine = lib.mkForce "To start the treehouse installer again: sudo treehouse-install";
  programs.bash.loginShellInit = ''
    if [ "$(tty)" = /dev/tty1 ]; then sudo ${install}/bin/treehouse-install; fi
  '';
}
