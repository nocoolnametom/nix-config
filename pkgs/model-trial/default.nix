{
  lib,
  bubblewrap,
  python3,
  writeShellApplication,
}:

# Fetches candidate models on request and measures them: speed, and small
# tasks given to a throwaway Hermes. See model_trial.py and the NixOS module
# hosts/common/optional/services/model-trials.nix, which sandboxes it.
writeShellApplication {
  name = "model-trial";

  runtimeInputs = [
    bubblewrap
    python3
  ];

  text = ''
    exec ${python3.interpreter} -I ${./model_trial.py} "$@"
  '';

  # The tasks a trial gives its agent; the module passes their path in.
  passthru.tasks = ./tasks;

  meta = {
    description = "Fetch candidate GGUF models and measure them with a throwaway agent";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "model-trial";
  };
}
