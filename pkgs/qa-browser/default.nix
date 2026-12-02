{
  lib,
  python3,
  playwright-driver,
  writeShellApplication,
  writeText,
}:

# Headless-Chromium page checker for local HTML builds: screenshots at
# desktop, high-DPI laptop and phone sizes, console and page errors, blocked
# non-local requests and horizontal overflow, as JSON. Drives Chromium over a
# pipe, so it needs no network access, loopback included.
let
  python = python3.withPackages (ps: [ ps.playwright ]);
in
writeShellApplication {
  name = "qa-browser";

  runtimeInputs = [ python ];

  text = ''
    export PLAYWRIGHT_BROWSERS_PATH=${playwright-driver.browsers}
    export PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS=true
    exec ${python.interpreter} ${writeText "qa_browser.py" (builtins.readFile ./qa_browser.py)} "$@"
  '';

  meta = {
    description = "Check a local web page in headless Chromium at several screen sizes";
    license = lib.licenses.mit;
    platforms = lib.platforms.linux;
    mainProgram = "qa-browser";
  };
}
