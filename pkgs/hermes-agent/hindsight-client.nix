{
  python,
  src,
}:
python.pkgs.buildPythonPackage {
  pname = "hindsight-client";
  version = "1.3.0";
  src = "${src}/hindsight-clients/python";
  pyproject = true;
  build-system = [ python.pkgs.hatchling ];

  # Hermes's sealed venv supplies the client's runtime dependencies. Adding
  # nixpkgs copies would collide with its locked packages.
  dontCheckRuntimeDeps = true;
  doCheck = false;
}
