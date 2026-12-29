{ inputs, ... }:
let
  username = "tdoggett";
  uid = 1000;
  handle = "nocoolnametom";
in
{
  inherit (inputs.nix-secrets)
    userFullName
    handles
    domain
    homeDomain
    homelabTld
    homelabDomain
    healthDomain
    email
    networking
    work
    calendars
    sso
    ntfy
    ;
  friendBlogDomain = inputs.nix-secrets.networking.blog.friends.domain;
  # Named places (map coordinates, Bouncie geo-zone name) and vehicles (Bouncie
  # IMEI, Hubitat device). Fallbacks keep older nix-secrets revisions evaluating.
  locations = inputs.nix-secrets.locations or { };
  vehicles = inputs.nix-secrets.vehicles or { };
  # GitHub App used by Hermes (app.id, app.installationId); its private key is
  # the sops secret homelab/hermes/github-app-key.
  github = inputs.nix-secrets.github or { };
  # Library layout on feanor (libraries.kavitanManga: Kavitan's manga library
  # folders, relative to the limited-access library folder).
  libraries = inputs.nix-secrets.libraries or { };
  # Strings the no-identifying-values commit hook refuses (public-repo-guard.nix).
  publicRepo = inputs.nix-secrets.publicRepo or { };

  inherit username handle uid;

  # Conventional location of this nix-config working-tree checkout. Both
  # variants are provided because the home-directory prefix differs by OS;
  # consumers pick the right one with e.g. `pkgs.stdenv.hostPlatform.isDarwin`. Used by
  # widgets and tooling that want to link to the editable source file
  # rather than the read-only /nix/store path.
  nixConfigPath = {
    darwin = "/Users/${username}/Projects/${handle}/nix-config";
    linux = "/home/${username}/Projects/${handle}/nix-config";
  };
  gitHubEmail = "810877+nocoolnametom@users.noreply.github.com";
  gitLabEmail = "2724098-nocoolnametom@users.noreply.gitlab.com";
  persistFolder = "/persist";
  # Fake DNS domain assigned by the home router to local hostnames
  # (e.g., smeagol.doggett.home, estel.doggett.home)
  homeLanDomain = "doggett.home";
  use-hy3 = true;

  # SSO Proxy type constants - use these instead of magic strings
  proxyTypes = {
    authentik = "authentik"; # Authentik's built-in proxy provider
    oauth2 = "oauth2"; # Generic OAuth2-proxy (works with any OIDC provider like Kanidm, Keycloak, etc.)
    oidc = "oidc"; # Direct OIDC integration (service handles auth internally)
    none = null; # No SSO/proxy
  };

  yubikey.identifiers = {
    ykbackup = 22910125;
    ykkeychain = 16961659;
    yklappy = 22373686;
    ykmbp = 22373683;
    ykmacbookc = 35911238;
    yknfc = 35821306;
  };

  homepage = {
    serviceBlacklist = [
      "archerstashvr"
      "stashvr"
    ];
  };
}
