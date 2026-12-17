# Amazon Orders MCP server 3.0.4 — a read-only MCP server over the
# `amazon-orders` library (built on `amazon-auth`). Not published to nixpkgs,
# so it is packaged here from the PyPI sdists. Only the stdio transport is
# wired into barliman's Hermes Agent; no secrets are taken from the host.
{
  lib,
  python3Packages,
  fetchurl,
  playwright-driver,
  writeShellApplication,
}:

let
  amazon-auth = python3Packages.buildPythonPackage rec {
    pname = "amazon-auth";
    version = "1.1.4";
    pyproject = true;
    src = fetchurl {
      # PyPI hosts the sdist under the underscore name; the dash-named
      # fetchPypi URL 404s.
      url = "mirror://pypi/a/amazon-auth/amazon_auth-1.1.4.tar.gz";
      hash = "sha256-UrJjpALp50PPuSdtJP6pClrRziXUoLT/oCAkLeoXIuQ=";
    };
    build-system = [ python3Packages.setuptools ];
    propagatedBuildInputs = [
      python3Packages.click
      python3Packages.requests
      python3Packages.beautifulsoup4
      python3Packages.pyyaml
      python3Packages.pillow
      python3Packages.pyotp
      # browser extra: headless-browser session sign-in
      python3Packages.playwright
    ];
    pythonImportsCheck = [ "amazonauth" ];
    doCheck = false;
    meta = {
      description = "A Python library for Amazon sign-in and session handling";
      homepage = "https://github.com/alexdlaird/amazon-auth";
      license = lib.licenses.mit;
      platforms = lib.platforms.linux;
    };
  };

  amazon-orders = python3Packages.buildPythonPackage rec {
    pname = "amazon-orders";
    version = "6.0.3";
    pyproject = true;
    src = fetchurl {
      # PyPI hosts the sdist under the underscore name; the dash-named
      # fetchPypi URL 404s.
      url = "mirror://pypi/a/amazon-orders/amazon_orders-6.0.3.tar.gz";
      hash = "sha256-67N+V9h7uw6GIYabzyE93LLxdHs4KxSoxdns9n7whA0=";
    };
    build-system = [ python3Packages.setuptools ];
    propagatedBuildInputs = [
      amazon-auth
      python3Packages.click
      python3Packages.requests
      python3Packages.pillow
      python3Packages.beautifulsoup4
      python3Packages.pyyaml
      python3Packages.python-dateutil
      python3Packages.pyotp
    ];
    pythonImportsCheck = [ "amazonorders" ];
    doCheck = false;
    meta = {
      description = "A Python library (and CLI) for Amazon order history, line items, and transactions";
      homepage = "https://github.com/alexdlaird/amazon-orders";
      license = lib.licenses.mit;
      platforms = lib.platforms.linux;
    };
  };

  amazon-orders-mcp-pkg = python3Packages.buildPythonPackage rec {
    pname = "amazon-orders-mcp";
    version = "3.0.4";
    pyproject = true;
    src = fetchurl {
      # PyPI hosts the sdist under the underscore name; the dash-named
      # fetchPypi URL 404s.
      url = "https://files.pythonhosted.org/packages/fd/37/4506fdc3852f793fc7dc4393044adbd8c2a7be2efb27cd1d4a41223f7b9f/amazon_orders_mcp-3.0.4.tar.gz";
      hash = "sha256-aVLcxWvbtdP02L4sN58huRiuTGDcMp43LUnd0/jLO8o=";
    };
    build-system = [ python3Packages.setuptools ];
    propagatedBuildInputs = [
      amazon-orders
      amazon-auth
      python3Packages.mcp
    ];
    pythonImportsCheck = [ "amazonorders_mcp" ];
    doCheck = false;
    meta = {
      description = "An MCP server for Amazon order history, line items, and transactions, built on amazon-orders";
      homepage = "https://github.com/alexdlaird/amazon-orders-mcp";
      license = lib.licenses.mit;
      mainProgram = "amazon-orders-mcp";
      platforms = lib.platforms.linux;
    };
  };

  # The Python package ships no browser: the Playwright driver it depends on
  # does not bundle one, and browser-backed Amazon sign-in fails with a clean
  # service HOME. Wrap the console script and point it at Playwright's Chromium
  # from the pinned nixpkgs browsers (as pkgs/qa-browser does).
  amazon-orders-mcp = writeShellApplication {
    name = "amazon-orders-mcp";

    runtimeInputs = [ amazon-orders-mcp-pkg ];

    text = ''
      export PLAYWRIGHT_BROWSERS_PATH=${playwright-driver.browsers}
      export PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS=true
      exec ${lib.getExe amazon-orders-mcp-pkg} "$@"
    '';

    meta = {
      description = "An MCP server for Amazon order history, line items, and transactions, built on amazon-orders";
      homepage = "https://github.com/alexdlaird/amazon-orders-mcp";
      license = lib.licenses.mit;
      mainProgram = "amazon-orders-mcp";
      platforms = lib.platforms.linux;
    };
  };

in
amazon-orders-mcp
