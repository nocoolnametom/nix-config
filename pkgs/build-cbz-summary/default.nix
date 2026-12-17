{
  lib,
  stdenvNoCC,
  makeWrapper,
  # Magiv3's model code needs transformers 4.x (it fails to load on 5.x), so the
  # whole tool runs on an older release's Python set (pkgs/default.nix passes
  # nixos-24.11's: transformers 4.46, torch 2.5).
  magiPython3Packages,
}:

# A CBZ comic or manga into a searchable screenplay with a plot summary: Magiv3
# marks people and text regions on each page (CPU), a vision LLM on an
# OpenAI-style API reads the pages, and a text pass writes the summary.
# Configuration is TOML (/etc/build-cbz-summary/config.toml, then the user's,
# then --config files); see the top of build_cbz_summary.py.
# With --write-comicinfo it also fills the book's ComicInfo.xml (comicinfo.py), and
# with --write-tags it sets Tags and Genre from a tag vocabulary (tags.py).
# On shared machines it can wait for room on the model server and stop on low memory,
# and it can flag books for review before writing anything (guard.py).
# Tests: screenplay, comicinfo, tags, guard and build_cbz_summary (*.test.py)
# (offline; see their tops), also run at build time.
let
  python = magiPython3Packages.python.withPackages (
    p: with p; [
      pillow
      # Magiv3 (ragavsachdeva/magiv3) remote code
      torch
      transformers
      einops
      timm
      pytorch-metric-learning
      shapely
      matplotlib
      networkx
      numpy
    ]
  );
  share = "share/build-cbz-summary";
in
stdenvNoCC.mkDerivation {
  pname = "build-cbz-summary";
  version = "0.4.0";

  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.fileFilter (f: f.hasExt "py") ./.;
  };

  nativeBuildInputs = [ makeWrapper ];
  dontBuild = true;

  installPhase = ''
    runHook preInstall
    mkdir -p $out/${share} $out/bin
    cp screenplay.py magi.py comicinfo.py tags.py guard.py build_cbz_summary.py $out/${share}/
    makeWrapper ${python}/bin/python3 $out/bin/build-cbz-summary \
      --add-flags "-I $out/${share}/build_cbz_summary.py"
    runHook postInstall
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    cp screenplay.test.py comicinfo.test.py tags.test.py guard.test.py build_cbz_summary.test.py $out/${share}/
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/screenplay.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/comicinfo.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/tags.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/guard.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/build_cbz_summary.test.py
    rm $out/${share}/*.test.py
    $out/bin/build-cbz-summary --help > /dev/null
    runHook postInstallCheck
  '';

  passthru = { inherit python; };

  meta = {
    description = "Turn a CBZ comic into a searchable screenplay and plot summary with a vision LLM";
    mainProgram = "build-cbz-summary";
    platforms = lib.platforms.linux;
  };
}
