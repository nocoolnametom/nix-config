{
  lib,
  python3,
  writeShellApplication,
  writeText,
}:

# Read-only image inventory and review viewer. Stdlib-only Python 3.
# No deletion logic.
writeShellApplication {
  name = "image-cleanup";

  runtimeInputs = [ python3 ];

  text = ''
    exec ${python3.interpreter} ${writeText "image_cleanup.py" (builtins.readFile ./image_cleanup.py)} "$@"
  '';

  meta = {
    description = "Read-only image inventory and review viewer for ComfyUI/InvokeAI/Stash images";
    license = lib.licenses.mit;
    platforms = lib.platforms.unix;
  };
}
