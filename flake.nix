{
  description = "treehouse: a fast, shared machine for AI coding agents, as a NixOS add-on (docs/nixos.md)";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11";

  outputs = { self, nixpkgs }:
    let
      lib = nixpkgs.lib;
      systems = [ "x86_64-linux" ];
      forAll = f: lib.genAttrs systems (system: f system nixpkgs.legacyPackages.${system});
      # the commit this flake was built from (update.json and the dashboard show it)
      version = self.shortRev or self.dirtyShortRev or "dev";

      rescueSystem = system: lib.nixosSystem {
        modules = [ ./nix/rescue-image.nix { nixpkgs.hostPlatform = system; } ];
      };
    in
    {
      nixosModules.default = import ./nix/module.nix { inherit self; };
      nixosModules.treehouse = self.nixosModules.default;

      packages = forAll (system: pkgs: {
        treehouse = pkgs.callPackage ./nix/package.nix { inherit version; };
        default = self.packages.${system}.treehouse;
        # the rescue system: kernel + initrd (store in RAM) + the command line that starts it
        rescue =
          let r = rescueSystem system; b = r.config.system.build; in
          pkgs.runCommand "treehouse-rescue" {
            passthru.cmdline = lib.concatStringsSep " " ([ "init=${b.toplevel}/init" ] ++ r.config.boot.kernelParams);
          } ''
            mkdir $out
            ln -s ${b.kernel}/${r.config.system.boot.loader.kernelFile} $out/bzImage
            ln -s ${b.netbootRamdisk}/initrd $out/initrd
          '';
        setup = pkgs.callPackage ./nix/tools.nix { inherit self; };
        # a USB stick that installs NixOS with treehouse on an empty drive (docs/nixos.md 2.1)
        installer = (lib.nixosSystem {
          modules = [ (import ./nix/installer-image.nix { inherit self nixpkgs; }) { nixpkgs.hostPlatform = system; } ];
        }).config.system.build.isoImage;
        # the same image with the answers added, as a file (treehouse-stick file --help); on a drive: treehouse-stick plan
        usb-auto = pkgs.writeShellApplication {
          name = "treehouse-usb-auto";
          runtimeInputs = [ pkgs.python3 ];
          text = ''TREEHOUSE_LIB=${./lib} exec python3 ${./nix/tools/treehouse-stick} file --image ${self.packages.${system}.installer}/iso/treehouse-installer.iso "$@"'';
        };
        # a disk image like a fresh NixOS install, to try treehouse-setup on (nix/tests/uefi-vm.sh)
        test-fresh-image = import ./nix/tests/fresh-image.nix { inherit pkgs lib nixpkgs; };
      });

      apps = forAll (system: pkgs: {
        setup = { type = "app"; program = "${self.packages.${system}.setup}/bin/treehouse-setup"; };
        convert = { type = "app"; program = "${self.packages.${system}.setup}/bin/treehouse-convert"; };
        default = self.apps.${system}.setup;
      });

      checks = forAll (system: pkgs: import ./nix/tests { inherit self pkgs lib nixpkgs; });

      formatter = forAll (system: pkgs: pkgs.nixfmt);
    };
}
