{ lib, stdenvNoCC, python3, bash, version ? "dev" }:
# treehouse's code as a package, laid out the way install.sh lays it out on other distros:
#   $out/lib/sharedbox      what install.sh copies to /usr/lib/sharedbox (the NixOS module points that path here)
#   $out/share/sharedbox    what install.sh copies to /usr/share/sharedbox
#   $out/lib/systemd/system treehouse's unit files (the module declares which ones start)
#   $out/share/treehouse/src  the repo itself (install.sh --state-only runs from here)
stdenvNoCC.mkDerivation {
  pname = "treehouse";
  inherit version;
  src = lib.cleanSourceWith {
    src = ../.;
    filter = path: type:
      let rel = lib.removePrefix (toString ../. + "/") (toString path); in
      !(lib.hasPrefix "tests" rel || lib.hasPrefix "docs/img" rel || lib.hasPrefix ".git" rel
        || lib.hasPrefix "nix/tests" rel || lib.hasSuffix ".pyc" rel || lib.hasInfix "__pycache__" rel
        || rel == "flake.lock" || rel == "result");
  };
  buildInputs = [ python3 bash ];
  dontConfigure = true;
  dontBuild = true;
  installPhase = ''
    runHook preInstall
    install -d $out/lib/systemd/system $out/share/treehouse
    # the same file list install.sh uses on other distros
    bash install.sh --code-to $out
    install -m 644 systemd/* $out/lib/systemd/system/
    cp -r . $out/share/treehouse/src
    chmod -R u+w $out/share/treehouse/src
    echo ${version} > $out/share/treehouse/VERSION
    runHook postInstall
  '';
  # #!/usr/bin/python3 -I and #!/bin/bash become store paths: treehouse's own programs never depend on
  # envfs or on what is on PATH (the agents' own scripts still can, through envfs).
  postFixup = ''
    patchShebangs --host $out/lib/sharedbox $out/share/treehouse/src/lib $out/share/treehouse/src/bin \
      $out/share/treehouse/src/install.sh
    # treehouse's modules compiled once, here: the store is read-only, so without this every run of every timer
    # (several a minute) compiles each module it imports again (measured: ~0.1 s of CPU per fed-sync run, on
    # top of the run's own work). Other distros write __pycache__ beside the modules at the first root run.
    # unchecked-hash: a store path never changes, so Python needn't compare it with the source.
    ${python3}/bin/python3 -m compileall -q -j 0 --invalidation-mode unchecked-hash $out/lib/sharedbox
  '';
  meta = {
    description = "treehouse: a fast, shared machine for AI coding agents";
    homepage = "https://github.com/mh-anwar/treehouse";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
  };
}
