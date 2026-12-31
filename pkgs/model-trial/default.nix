{
  lib,
  python3,
  writeShellApplication,
  writeText,
}:

# Fetches candidate models on request and measures them: speed, and small
# tasks given to a throwaway Hermes. See model_trial.py and the NixOS module
# hosts/common/optional/services/model-trials.nix, which sandboxes it.
writeShellApplication {
  name = "model-trial";

  runtimeInputs = [ python3 ];

  text = ''
    exec ${python3.interpreter} -I ${writeText "model_trial.py" (builtins.readFile ./model_trial.py)} "$@"
  '';

  meta = {
    description = "Fetch candidate GGUF models and measure them with a throwaway agent";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "model-trial";
  };
}
