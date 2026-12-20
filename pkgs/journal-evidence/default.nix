{
  lib,
  python3,
  openssh,
  writeShellApplication,
}:

writeShellApplication {
  name = "journal-evidence";

  runtimeInputs = [
    python3
    openssh
  ];

  text = ''
    exec ${python3.interpreter} ${builtins.readFile ./journal_evidence.py} "$@"
  '';

  meta = {
    description = "Read‑only journalctl query tool for allowed hosts (bill, smeagol) with sanitisation and rate‑limiting.";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "journal-evidence";
  };
}
