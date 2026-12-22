{ lib, stdenvNoCC, python3, makeWrapper, nix, nixos-install-tools, efibootmgr, util-linux, coreutils, openssh, grub2,
  gnutar, gzip, rsync, iproute2, iputils, tailscale, systemd, self }:
# treehouse-setup, treehouse-convert, treehouse-remove-old, treehouse-switch and the checks they use (nix/tools/*;
# docs/nixos.md sections 2, 6 and 7)
stdenvNoCC.mkDerivation {
  pname = "treehouse-tools";
  version = self.shortRev or self.dirtyShortRev or "dev";
  src = ./tools;
  nativeBuildInputs = [ makeWrapper ];
  buildInputs = [ python3 ];
  dontBuild = true;
  installPhase = ''
    install -d $out/bin
    for f in treehouse-setup treehouse-convert treehouse-remove-old treehouse-switch treehouse-grub-entries treehouse-firewall-check; do
      install -m 755 $f $out/bin/$f
    done
    patchShebangs $out/bin
    # the system's own tools first (the running NixOS or Debian), these as the fallback
    for f in $out/bin/*; do
      wrapProgram $f --set-default TREEHOUSE_NIXOS_RELEASE ${lib.trivial.release} --suffix PATH : ${lib.makeBinPath [ nix nixos-install-tools efibootmgr util-linux coreutils
        openssh gnutar gzip rsync iproute2 iputils tailscale systemd grub2 ]}
    done
  '';
}
