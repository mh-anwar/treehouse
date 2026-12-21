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
      !(lib.hasPrefix "tests" rel || lib.hasPrefix "docs" rel || lib.hasPrefix ".git" rel
        || lib.hasPrefix "nix/tests" rel || lib.hasSuffix ".pyc" rel || lib.hasInfix "__pycache__" rel
        || rel == "flake.lock" || rel == "result");
  };
  buildInputs = [ python3 bash ];
  dontConfigure = true;
  dontBuild = true;
  installPhase = ''
    runHook preInstall
    lib=$out/lib/sharedbox share=$out/share/sharedbox
    install -d $lib $share $out/lib/systemd/system $out/share/treehouse
    for f in lib/sb*.py; do install -m 644 "$f" "$lib/"; done
    for f in box sharedbox-admin sharedbox-janitor sharedbox-web sharedbox-tools sharedbox-health sharedbox-update \
             sharedbox-gate sharedbox-tune sharedbox-backup sharedbox-checkq sharedbox-netguard sharedbox-wifi-guard \
             sharedbox-cmd-guard; do
      install -m 755 "lib/$f" "$lib/$f"
    done
    for f in sharedbox-docker sharedbox-heavy sharedbox-agent-guard; do install -m 755 "bin/$f" "$lib/$f"; done
    install -m 644 share/AGENTS.md share/HELP.md share/skills-follow.py share/profile.sh "$share/"
    install -m 755 share/cloudflare-setup.sh "$share/"
    install -d "$share/crash-review"
    install -m 644 share/crash-review/RULES.md share/crash-review/dedupe_key.py share/crash-review/T3-LINKS.md "$share/crash-review/"
    cp -r share/skel share/skills share/team "$share/"
    chmod -R u=rwX,go=rX "$share"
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
  '';
  meta = {
    description = "treehouse: a fast, shared machine for AI coding agents";
    homepage = "https://github.com/mh-anwar/treehouse";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
  };
}
