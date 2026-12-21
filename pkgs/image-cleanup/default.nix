{
  lib,
  python3,
  writeShellApplication,
  writeText,
}:

# Image inventory, review viewer, and manifest-driven deletion runner.
# Stdlib-only Python 3. Dry run by default; nothing is deleted without --apply.
writeShellApplication {
  name = "image-cleanup";

  runtimeInputs = [ python3 ];

  text = ''
    exec ${python3.interpreter} ${writeText "image_cleanup.py" (builtins.readFile ./image_cleanup.py)} "$@"
  '';

  meta = {
    description = "Image inventory, review viewer and deletion runner for ComfyUI/InvokeAI/Stash images";
    license = lib.licenses.mit;
    platforms = lib.platforms.unix;
  };
}
