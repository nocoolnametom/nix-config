{
  lib,
  stdenvNoCC,
  makeWrapper,
  bash,
  coreutils,
  python3,
}:

# Normalizes the Tags in CBZ ComicInfo.xml files against a tag vocabulary kept
# outside this package (aliases, implied tags, removals), and repairs metadata
# that was copied onto the wrong books. Shows what would change unless --write
# is given; see the top of normalize_cbz_tags.py for the data files.
# The vocabulary (tags.py) and archive (comicinfo.py) code is build-cbz-summary's.
# Tests: normalize_cbz_tags.test.py (offline; see its top), also run at build time.
let
  # screenplay.py, which comicinfo.py imports, needs Pillow (and sidecar.py)
  python = python3.withPackages (p: [ p.pillow ]);
  share = "share/normalize-cbz-tags";
in
stdenvNoCC.mkDerivation {
  pname = "normalize-cbz-tags";
  version = "0.1.0";

  src = lib.fileset.toSource {
    root = ../.;
    fileset = lib.fileset.unions [
      ./normalize_cbz_tags.py
      ./normalize_cbz_tags.test.py
      ../cbz-summary-batch/book_lock.py
      ../build-cbz-summary/comicinfo.py
      ../build-cbz-summary/screenplay.py
      ../build-cbz-summary/people.py
      ../build-cbz-summary/sidecar.py
      ../build-cbz-summary/tags.py
    ];
  };

  nativeBuildInputs = [ makeWrapper ];
  dontBuild = true;

  doCheck = true;
  checkPhase = ''
    runHook preCheck
    PYTHONDONTWRITEBYTECODE=1 ${python}/bin/python3 -I normalize-cbz-tags/normalize_cbz_tags.test.py
    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall
    mkdir -p $out/${share} $out/bin
    cp normalize-cbz-tags/normalize_cbz_tags.py build-cbz-summary/{comicinfo,screenplay,people,sidecar,tags}.py $out/${share}/
    cp cbz-summary-batch/book_lock.py $out/${share}/
    makeWrapper ${python}/bin/python3 $out/bin/normalize-cbz-tags \
      --add-flags "-I $out/${share}/normalize_cbz_tags.py"
    makeWrapper ${python}/bin/python3 $out/bin/cbz-book-lock \
      --prefix PATH : ${
        lib.makeBinPath [
          bash
          coreutils
        ]
      } \
      --add-flags "-I $out/${share}/book_lock.py"
    runHook postInstall
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    $out/bin/normalize-cbz-tags --help > /dev/null
    $out/bin/cbz-book-lock --help > /dev/null
  '';

  meta = {
    description = "Normalize CBZ ComicInfo tags against a tag vocabulary";
    mainProgram = "normalize-cbz-tags";
    platforms = lib.platforms.unix;
  };
}
