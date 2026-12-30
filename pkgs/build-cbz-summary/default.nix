{
  lib,
  stdenvNoCC,
  makeWrapper,
  fetchFromGitHub,
  python3,
}:

# A CBZ comic or manga into a searchable screenplay with a plot summary: Magiv3
# marks people and text regions on each page (CPU or GPU), a vision LLM on an
# OpenAI-style API reads the pages, and a text pass writes the summary.
# Configuration is TOML (/etc/build-cbz-summary/config.toml, then the user's,
# then --config files); see the top of build_cbz_summary.py.
# With --write-comicinfo it also fills the book's ComicInfo.xml (comicinfo.py), and
# with --write-tags it sets Tags and Genre from a tag vocabulary (tags.py).
# On shared machines it can wait for room on the model server and stop on low memory,
# (guard.py). --series-cast links people between a directory's chapters (series_cast.py,
# and cast_links.py, cast_volume.py and cast_partners.py once they are all read). With --sidecars it
# keeps its output beside the book in .magiv/ and .screenplay/ (sidecar.py).
# Tests: every *.test.py here
# (offline; see their tops), also run at build time.
#
# torch is whatever the package set builds: with nixpkgs' rocmSupport (or cudaSupport)
# Magiv3 can run on the GPU (--device cuda; ROCm uses the same name).
let
  # Magiv3's model code is written for transformers 4.4x: 4.50+ dropped generate() from
  # plain models and changed the generation cache, and 4.56+ has a built-in Florence-2
  # that the Auto classes pick instead of Magiv3's own. 4.46.3 gives the same output as
  # before (tested on CPU and GPU); it needs huggingface-hub below 1.0.
  magiPython = python3.override {
    self = magiPython;
    packageOverrides = self: super: {
      huggingface-hub = super.huggingface-hub.overridePythonAttrs (o: rec {
        version = "0.36.2";
        src = fetchFromGitHub {
          owner = "huggingface";
          repo = "huggingface_hub";
          tag = "v${version}";
          hash = "sha256-cUp5Mm8vgJI/0N/9inQVedGWRde8lioduFoccq6b7UE=";
        };
        doCheck = false;
      });
      transformers = super.transformers.overridePythonAttrs (o: rec {
        version = "4.46.3";
        src = fetchFromGitHub {
          owner = "huggingface";
          repo = "transformers";
          tag = "v${version}";
          hash = "sha256-unQ1BypPv3fcFLCq4yoyat4pNy4ub5kgKfQRnfhuaGI=";
        };
        # Newer tokenizers than 4.46 asks for; only the version check objects.
        pythonRelaxDeps = (o.pythonRelaxDeps or [ ]) ++ [ "tokenizers" ];
        postPatch = (o.postPatch or "") + ''
          substituteInPlace src/transformers/dependency_versions_table.py \
            --replace-fail '"tokenizers>=0.20,<0.21"' '"tokenizers>=0.20"'
        '';
        doCheck = false;
      });
      # Their test suites are long and test torch more than themselves.
      tokenizers = super.tokenizers.overridePythonAttrs { doCheck = false; };
      timm = super.timm.overridePythonAttrs { doCheck = false; };
      pytorch-metric-learning = super.pytorch-metric-learning.overridePythonAttrs { doCheck = false; };
    };
  };
  python = magiPython.withPackages (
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
  version = "0.12.0";

  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.fileFilter (f: f.hasExt "py") ./.;
  };

  nativeBuildInputs = [ makeWrapper ];
  dontBuild = true;

  installPhase = ''
    runHook preInstall
    mkdir -p $out/${share} $out/bin
    cp screenplay.py people.py magi.py comicinfo.py tags.py guard.py sidecar.py series_cast.py cast_links.py cast_volume.py cast_partners.py score_cast.py build_cbz_summary.py $out/${share}/
    makeWrapper ${python}/bin/python3 $out/bin/build-cbz-summary \
      --add-flags "-I $out/${share}/build_cbz_summary.py"
    runHook postInstall
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    cp screenplay.test.py people.test.py comicinfo.test.py tags.test.py guard.test.py series_cast.test.py cast_links.test.py cast_volume.test.py cast_partners.test.py score_cast.test.py build_cbz_summary.test.py $out/${share}/
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/screenplay.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/people.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/comicinfo.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/tags.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/guard.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/series_cast.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/cast_links.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/cast_volume.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/cast_partners.test.py
    HOME=$TMPDIR ${python}/bin/python3 -I $out/${share}/score_cast.test.py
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
