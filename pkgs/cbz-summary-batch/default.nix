{
  lib,
  stdenvNoCC,
  makeWrapper,
  python3,
  openssh,
}:

# Runs build-cbz-summary (and normalize-cbz-tags) over a CBZ library on another host, in two
# stages (Magiv3, then the screenplay; sidecar files kept beside each book),
# one book at a time over SSH, with a queue that survives restarts. Report mode records
# what would change; write mode copies each book back only if it is unchanged meanwhile.
# See the top of cbz_summary_batch.py; the NixOS service is
# hosts/common/optional/services/cbz-summary-batch.nix.
# Tests: cbz_summary_batch.test.py (offline, fake ssh and tools), also run at build time.
let
  share = "share/cbz-summary-batch";
in
stdenvNoCC.mkDerivation {
  pname = "cbz-summary-batch";
  version = "0.4.1";

  src = lib.fileset.toSource {
    root = ./.;
    fileset = lib.fileset.fileFilter (f: f.hasExt "py") ./.;
  };

  nativeBuildInputs = [ makeWrapper ];
  dontBuild = true;

  doCheck = true;
  checkPhase = ''
    runHook preCheck
    HOME=$TMPDIR PYTHONDONTWRITEBYTECODE=1 ${python3}/bin/python3 -I cbz_summary_batch.test.py
    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall
    mkdir -p $out/${share} $out/bin
    cp cbz_summary_batch.py book_lock.py $out/${share}/
    makeWrapper ${python3}/bin/python3 $out/bin/cbz-summary-batch \
      --prefix PATH : ${lib.makeBinPath [ openssh ]} \
      --add-flags "-I $out/${share}/cbz_summary_batch.py"
    runHook postInstall
  '';

  doInstallCheck = true;
  installCheckPhase = ''
    $out/bin/cbz-summary-batch --help > /dev/null
  '';

  meta = {
    description = "Run build-cbz-summary over a remote CBZ library, one book at a time";
    mainProgram = "cbz-summary-batch";
    platforms = lib.platforms.unix;
  };
}
