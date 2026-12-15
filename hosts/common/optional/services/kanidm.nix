{
  pkgs,
  lib,
  config,
  configVars,
  ...
}:
let
  # Transform nix-secrets users structure to Kanidm persons format
  personsFromSecrets = lib.mapAttrs (username: userData: {
    displayName = userData.displayName;
    mailAddresses = [ userData.email ];
    groups = userData.groups ++ [ "service_users" ]; # Add service_users to all users
    # Note: Passwords must be set via Kanidm web UI or CLI after provisioning
    # Declarative provisioning doesn't support passwordFile
  }) configVars.sso.users;

  # Transform nix-secrets groups structure to Kanidm groups format
  groupsFromSecrets = lib.mapAttrs (groupName: groupData: {
    # Groups can have additional metadata if needed
  }) configVars.sso.groups;

  # Helper function to get groups for a service from nix-secrets
  getServiceGroups =
    serviceName:
    let
      # Find all groups that grant access to this service
      matchingGroups = lib.filter (
        groupName:
        let
          group = configVars.sso.groups.${groupName};
        in
        builtins.elem serviceName group.services
      ) (builtins.attrNames configVars.sso.groups);
    in
    matchingGroups;

  # Helper to generate scopeMaps for a service
  # If service has specific group requirements, only those groups get access
  # Otherwise, service_users (default) gets access
  makeScopeMaps =
    serviceName:
    let
      requiredGroups = getServiceGroups serviceName;
      scopes = [
        "openid"
        "email"
        "profile"
      ];
    in
    if requiredGroups == [ ] then
      # No specific groups required - use service_users (default access)
      { service_users = scopes; }
    else
      # Specific groups required - only those groups get access
      lib.listToAttrs (
        map (group: {
          name = group;
          value = scopes;
        }) requiredGroups
      );

  # Tile images on the Kanidm apps page: kanidm-icons/<client name>.<ext>
  # becomes that OAuth2 client's imageFile (svg, png, jpg, gif or webp; raster
  # images at most 1024x1024). Drop in a file named after a client to add one;
  # a file without a matching client would provision an incomplete client.
  # Most came from the retired Authentik instance's application icons.
  # Clients for services that run on this (the Kanidm) host are shown only
  # while their service is enabled here: disable one in this host's config
  # and its tile disappears at the next rebuild, re-enable it and it returns.
  # Clients for services on other hosts are always shown.
  # The arion-based apps have no enable option; their project existing is it.
  arionProjects = config.virtualisation.arion.projects or { };
  localServiceEnabled = {
    audiobookshelf = config.services.audiobookshelf.enable;
    autocaliweb = arionProjects ? autocaliweb;
    immich = config.services.immich.enable;
    jellyfin = config.services.jellyfin.enable;
    kavita = config.services.kavita.enable;
    kavitan = config.services.kavitan.enable or false;
    n8n = config.services.n8n.enable;
    navidrome = config.services.navidrome.enable;
    pinchflat = config.services.pinchflat.enable or false; # would run here if revived
    podfetch = arionProjects ? podfetch;
    tubearchivist = arionProjects ? tubearchivist;
    komodo = arionProjects ? komodo;
    # Not a local service: cirdan's DSM, retired 2026-10-11 when that NAS was
    # powered off for good. Listed as false purely so it lands in
    # inactiveClients and has its scope maps stripped - the client itself must
    # stay defined, because removing a provisioned client leaves a placeholder
    # uuid that Kanidm rejects on startup (see the note below).
    nas = false;
    mitracal = true;
    open-resume = true;
    monline = true;
  };

  # Disabled clients stay in Kanidm with no scope map, so nobody may use them
  # and they are off every apps page; kanidm-inactive-clients (below) removes
  # the scope maps provisioning leaves behind. (Not `present = false`:
  # deleting a client makes kanidm-provision record a placeholder uuid in
  # ext_idm_provisioned_entities, Kanidm rejects it, and kanidm.service fails
  # to start - seen with 1.11.2 on 2026-10-06.)
  inactiveClients = lib.attrNames (lib.filterAttrs (_: enabled: !enabled) localServiceEnabled);

  clientIcons = lib.mapAttrs' (
    file: _:
    lib.nameValuePair (builtins.head (builtins.match "(.*)\\.[^.]+" file)) (./kanidm-icons + "/${file}")
  ) (builtins.readDir ./kanidm-icons);

  # Helper: generate an OIDC client definition from name + options.
  # originUrl/originLanding are derived automatically from the service name and domain.
  makeClient =
    name: opts:
    let
      callbackPath = opts.callbackPath or "/oauth2/callback";
      domain = opts.domain or "homeDomain";
      url = "https://${configVars.networking.subdomains.${name}}.${configVars.${domain}}";
    in
    builtins.removeAttrs opts [
      "callbackPath"
      "domain"
    ]
    // {
      originUrl = "${url}${callbackPath}";
      originLanding = url;
    };

  # OAuth2-proxy clients (services without native OIDC support).
  # Each entry uses makeClient to derive originUrl/originLanding from the name.
  proxyClientDefinitions = {
    navidrome = makeClient "navidrome" {
      displayName = "Navidrome Music Server";
      preferShortUsername = true;
    };
    seerr = makeClient "seerr" {
      displayName = "Seerr Request System";
      callbackPath = "";
    };
    open-resume = makeClient "open-resume" {
      displayName = "Open Resume";
    };
    # Served on the personal domain from smeagol (see estel's caddy.nix), not homeDomain.
    comfyui = makeClient "comfyui" {
      displayName = "ComfyUI";
      domain = "domain";
    };
    comfyuimini = makeClient "comfyuimini" {
      displayName = "ComfyUI Mini";
      domain = "domain";
    };
    invokeai = makeClient "invokeai" {
      displayName = "InvokeAI";
      domain = "domain";
    };
    archerstashvr = makeClient "archerstashvr" {
      domain = "domain";
      displayName = "Archer Stash VR";
    };
    delugeweb = makeClient "delugeweb" {
      domain = "domain";
      displayName = "Deluge Web UI";
    };
    flood = makeClient "flood" {
      domain = "domain";
      displayName = "Flood Torrent UI";
    };
    nzbget = makeClient "nzbget" {
      domain = "domain";
      displayName = "NZBGet";
    };
    nzbhydra = makeClient "nzbhydra" {
      domain = "domain";
      displayName = "NZBHydra2 NZB Search";
    };
    pinchflat = makeClient "pinchflat" {
      domain = "domain";
      displayName = "Pinchflat YouTube Download";
      callbackPath = "";
    };
    radarr = makeClient "radarr" {
      domain = "domain";
      displayName = "Radarr Movies";
    };
    sonarr = makeClient "sonarr" {
      domain = "domain";
      displayName = "Sonarr TV";
    };
    stashvr = makeClient "stashvr" {
      domain = "domain";
      displayName = "Stash VR";
    };
    whisparr = makeClient "whisparr" {
      domain = "domain";
      displayName = "Whisparr";
    };
    whisparr-eros = makeClient "whisparr-eros" {
      domain = "domain";
      displayName = "Whisparr Eros";
    };
    tubearchivist = makeClient "tubearchivist" {
      domain = "domain";
      displayName = "TubeArchivist";
      preferShortUsername = true;
    };
    lemonade-api-key-page = makeClient "lemonade-api-key-page" {
      displayName = "Lemonade API Key";
    };
    hermes-api-key-page = makeClient "hermes-api-key-page" {
      domain = "domain";
      displayName = "Hermes Agent API Key";
    };
  };
  # Public clients and link-only tiles have no provisioned client secret.
  secretlessClients = [
    "podfetch"
    "hermeswebui"
    "stash"
    "archerstash"
  ];
  clientSecretName =
    name:
    "homelab/kanidm/${
      if builtins.hasAttr name proxyClientDefinitions then "oauth2" else "oidc"
    }/${name}/client-secret";
in
{
  # Per-host opt-in: import this module anywhere, then set services.kanidmSso.enable = true.
  # Using a dedicated option (rather than the global configVars.enableKanidmSSO flag) prevents
  # oauth2-proxy.nix from activating on estel/durin before their SOPS secrets are provisioned.
  options.services.kanidmSso.enable = lib.mkEnableOption "Kanidm SSO server";

  options.services.kanidmSso.email = {
    enable = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Run kanidm-mail-sender, which delivers Kanidm's queued messages (credential
        reset links) through the homelab SMTP relay, and turn on the login page's
        "Recover Account" link so people can mail themselves a reset link.
      '';
    };
    displayName = lib.mkOption {
      type = lib.types.str;
      default = configVars.sso.branding.displayName or "Single Sign-On";
      description = "Sender name and subject-line prefix of Kanidm's mail.";
    };
  };

  config = lib.mkIf config.services.kanidmSso.enable (
    lib.mkMerge [
      {
        # Credential reset links (Kanidm 1.11's web UI cannot create these):
        #
        #   kanidm-reset <username> [lifetime-seconds]     # default 86400 = 24h
        #
        # Run it on the Kanidm host (re-runs itself under sudo to read the
        # idm_admin password). It prints a one-time https://<sso>/ui/reset?token=
        # link; whoever opens it sets their own password / TOTP / passkey.
        #
        # With services.kanidmSso.email on (the default), people can instead use
        # "Recover Account" on the login page to have a link mailed to them, and
        # an admin can mail one with
        #   kanidm person credential send-reset-token <username> -D idm_admin
        # Mail delivery and the message queue:
        #   systemctl status kanidm-mail-sender; journalctl -u kanidm-mail-sender
        #   kanidm system message-queue list -D idm_admin
        #
        # Password-only vs MFA is an account policy stored in Kanidm's database,
        # not here. As set up 2026-10-05: idm_all_persons = "any" (password-only
        # allowed, which forces a 15-character minimum) and adults = "mfa". The
        # strictest policy across a person's groups wins, so only people outside
        # `adults` may skip the second factor. To inspect or change it:
        #   kanidm group get <group> -D idm_admin
        #   kanidm group account-policy credential-type-minimum <group> any|mfa|passkey -D idm_admin
        environment.systemPackages = [
          (pkgs.writeShellApplication {
            name = "kanidm-reset";
            text = ''
              if [ "$#" -lt 1 ] || [ "$#" -gt 2 ]; then
                echo "usage: kanidm-reset <username> [lifetime-seconds]" >&2
                exit 64
              fi
              if [ "$(id -u)" -ne 0 ]; then
                exec sudo "$0" "$@"
              fi

              # Throwaway HOME: the CLI caches its session token under ~/.cache.
              HOME="$(mktemp -d)"
              export HOME
              trap 'rm -rf "$HOME"' EXIT
              export KANIDM_URL=${lib.escapeShellArg config.services.kanidm.server.settings.origin}
              KANIDM_PASSWORD="$(cat ${config.sops.secrets."homelab/kanidm/admin-password".path})"
              export KANIDM_PASSWORD

              kanidm=${config.services.kanidm.package}/bin/kanidm
              "$kanidm" login -D idm_admin >/dev/null
              "$kanidm" person credential create-reset-token "$1" --ttl "''${2:-86400}" -D idm_admin
            '';
          })
        ];

        # Kanidm SSO Provider with declarative provisioning
        services.kanidm = {
          # Kanidm must be upgraded one minor at a time and cannot be downgraded. Before each
          # bump: `kanidmd domain upgrade-check` on feanor must say PASS (it did for 1.11 -> 1.12
          # on 2026-11-06), and make sure a fresh backup exists in /var/lib/kanidm/backups.
          # 1.11 reaches end-of-life 2026-12-01.
          package = pkgs.kanidmWithSecretProvisioning_1_12;

          server.enable = true;

          # `kanidm` CLI on PATH, pointed at this server (for the account-policy
          # commands noted above; log in first with `kanidm login -D idm_admin`).
          client.enable = true;
          client.settings.uri = config.services.kanidm.server.settings.origin;

          server.settings = {
            bindaddress = "0.0.0.0:${toString configVars.networking.ports.tcp.kanidm}";
            origin = "https://${configVars.networking.subdomains.kanidm}.${configVars.homeDomain}";
            domain = configVars.homeDomain;
            log_level = "info";
            # Kanidm insists on TLS, but nobody verifies this cert: estel's Caddy is
            # the public TLS terminator and proxies here with verification off. So
            # the host's existing homelab-CA cert does (tested 2026-10-03 on 1.11.2),
            # and no public cert or DNS-provider API key is needed on this host.
            tls_chain = config.sops.secrets."kanidm/tls-chain".path;
            tls_key = config.sops.secrets."kanidm/tls-key".path;
            # The module defaults to versions = 0, which disables online backups.
            # Nightly JSON dumps land in /var/lib/kanidm/backups (default path).
            online_backup.versions = 7;
          };

          # Declarative provisioning via kanidm-provision
          provision = {
            enable = true;
            idmAdminPasswordFile = config.sops.secrets."homelab/kanidm/admin-password".path;

            # Define groups - combining system groups with groups from nix-secrets
            groups = {
              kanidm_admins = { };
              service_users = { }; # Base group - all users get access to most services
            }
            // groupsFromSecrets;

            # Define persons (users) - imported from nix-secrets
            persons = personsFromSecrets;

            # OAuth2 and OIDC clients
            systems.oauth2 =
              lib.mapAttrs
                (
                  name: client:
                  client
                  // {
                    scopeMaps = makeScopeMaps name;
                  }
                  // lib.optionalAttrs (!builtins.elem name secretlessClients) {
                    basicSecretFile = config.sops.secrets.${clientSecretName name}.path;
                  }
                )
                (
                  proxyClientDefinitions
                  // {
                    # Native OIDC services (services with built-in OIDC support)
                    # Actual matches users by preferred_username against its own user
                    # names, so send the short name. Its openid-client keeps the RS256
                    # default for ID tokens, hence legacy crypto (RS256) for this client.
                    actual = makeClient "budget" {
                      displayName = "Actual Budget";
                      callbackPath = "/openid/callback";
                      preferShortUsername = true;
                      enableLegacyCrypto = true;
                    };

                    # HedgeDoc's generic OAuth2 login keys accounts on preferred_username
                    # and its passport-oauth2 strategy sends no PKCE.
                    hedgedoc = makeClient "hedgedoc" {
                      displayName = "HedgeDoc Notes Writer";
                      callbackPath = "/auth/oauth2/callback";
                      preferShortUsername = true;
                      allowInsecureClientDisablePkce = true;
                    };

                    # n8n signs in through the community n8n-oidc hook (n8n/default.nix),
                    # which uses PKCE and accepts ES256, and matches users by email.
                    n8n = makeClient "n8n" {
                      displayName = "n8n Automation";
                      callbackPath = "/auth/oidc/callback";
                    };

                    # Mealie finishes the OIDC flow on its /login page and matches users
                    # by email.
                    mealie = makeClient "mealie" {
                      displayName = "Mealie";
                      callbackPath = "/login";
                    };

                    miniflux = makeClient "miniflux" {
                      displayName = "Miniflux RSS Reader";
                      callbackPath = "/oauth2/oidc/callback";
                    };

                    # django-allauth's callback path contains the provider_id set in
                    # paperless.nix ("kanidm").
                    paperless = makeClient "paperless" {
                      displayName = "Paperless-ngx";
                      callbackPath = "/accounts/oidc/kanidm/login/callback/";
                    };

                    # Karakeep (next-auth + openid-client) keeps the RS256 default for ID
                    # tokens, hence legacy crypto (RS256) for this client.
                    karakeep = makeClient "karakeep" {
                      displayName = "Karakeep Bookmarks";
                      callbackPath = "/api/auth/callback/custom";
                      enableLegacyCrypto = true;
                    };

                    # Immich only supports one OAuth provider at a time. Switching from
                    # Authentik: set Immich's signing algorithm to ES256 (Kanidm's
                    # default) and its mobile redirect override to the
                    # /api/oauth/mobile-redirect URL below, so no app.immich:// scheme
                    # has to be registered here.
                    immich =
                      let
                        immichUrl = "https://${configVars.networking.subdomains.immich}.${configVars.homeDomain}";
                      in
                      {
                        displayName = "Immich Photos";
                        # Kanidm requires every redirect to be a secure origin once one is
                        # https, so http LAN addresses (feanor:<port>) cannot be added
                        # here; app schemes ("opaque origins") can.
                        originUrl = [
                          "${immichUrl}/auth/login"
                          "${immichUrl}/user-settings"
                          "${immichUrl}/api/oauth/mobile-redirect"
                          "app.immich:///oauth-callback"
                        ];
                        originLanding = immichUrl;
                      };

                    # Autocaliweb (Calibre-Web fork) has a single "generic" OAuth slot and
                    # matches logins to existing users by username, so short usernames
                    # land each person on their existing account. Its OAuth library
                    # (flask-dance) does not send PKCE; this is a confidential client
                    # authenticating with its secret, so PKCE is disabled for it alone.
                    autocaliweb = makeClient "calibreweb" {
                      displayName = "Calibre Web eBooks";
                      callbackPath = "/login/generic/authorized";
                      preferShortUsername = true;
                      allowInsecureClientDisablePkce = true;
                    };

                    # PodFetch's SPA does the code flow in the browser, so this is a
                    # public client (PKCE, no secret). Short usernames make the
                    # preferred_username claim `tdoggett`, which PodFetch matches against
                    # its existing users. See hosts/feanor/podfetch.nix for the
                    # /ui/token rewrite this flow depends on.
                    podfetch = makeClient "podfetch" {
                      displayName = "PodFetch Podcasts";
                      public = true;
                      preferShortUsername = true;
                      # Must equal PodFetch's OIDC_REDIRECT_URI exactly (see docker/podfetch.nix
                      # for why it is /ui/ and not /ui/login).
                      callbackPath = "/ui/";
                    };

                    # Kavita's OIDC callback is the fixed path /signin-oidc, and Kanidm
                    # matches redirect URIs exactly.
                    kavita = makeClient "kavita" {
                      displayName = "Kavita Comics";
                      callbackPath = "/signin-oidc";
                    };

                    # Served on the personal domain (see estel's caddy.nix), not homeDomain.
                    kavitan = makeClient "kavitan" {
                      displayName = "Kavita Private Comics";
                      domain = "domain";
                      callbackPath = "/signin-oidc";
                    };

                    # Served on the personal domain (see estel's caddy.nix), not homeDomain.
                    openwebui = makeClient "openwebui" {
                      displayName = "Open WebUI";
                      callbackPath = "/oauth/oidc/callback";
                    };

                    # Hermes Agent's web dashboard (home/tdoggett/common/optional/hermes). This
                    # must be a *public* client: Hermes 0.21.5's bundled self-hosted
                    # OIDC provider (plugins/dashboard_auth/self_hosted) is
                    # authorization-code + PKCE only, and upstream documents exactly
                    # three knobs for it - HERMES_DASHBOARD_OIDC_{ISSUER,CLIENT_ID,
                    # SCOPES}. There is no client-secret setting at all, so it never
                    # authenticates at the token endpoint. Provisioning this as a
                    # confidential client made Kanidm demand client auth and answer
                    # the code exchange with 401, which surfaced in the browser as
                    # "Provider unreachable: OIDC token endpoint returned 401".
                    # (`public` enforces PKCE and forbids basicSecretFile.)
                    #
                    # The same client signs in to the gateway's Webapp (Hermes 1.0's
                    # replacement for the dashboard) on its own hostname. Both build
                    # the callback as <public_url>/auth/callback. makeClient sets
                    # originUrl to the dashboard's only, so the list is set after it.
                    hermeswebui =
                      makeClient "hermeswebui" {
                        displayName = "Hermes Agent";
                        domain = "domain";
                        callbackPath = "/auth/callback";
                        public = true;
                      }
                      // {
                        originUrl = map (sub: "https://${sub}.${configVars.domain}/auth/callback") [
                          configVars.networking.subdomains.hermeswebui
                          configVars.networking.subdomains.hermes-app
                        ];
                      };

                    # Audiobookshelf keeps its OIDC settings in its own database (set in
                    # its admin UI); the secret there must equal this sops one.
                    # The mobile app comes back through the server's mobile-redirect.
                    audiobookshelf =
                      let
                        url = "https://${configVars.networking.subdomains.audiobookshelf}.${configVars.homeDomain}";
                      in
                      {
                        displayName = "Audiobookshelf";
                        # App schemes are "opaque origins" to Kanidm and allowed beside
                        # https; plain http (LAN) ones are not (see Immich).
                        originUrl = [
                          "${url}/auth/openid/callback"
                          "${url}/auth/openid/mobile-redirect"
                          "audiobookshelf://oauth"
                          "lissen://oauth" # Lissen, a third-party Android client
                        ];
                        originLanding = url;
                        preferShortUsername = true;
                      };

                    nas = makeClient "nas" {
                      displayName = "Cirdan NAS (DSM)";
                    };

                    # Beszel (PocketBase) keeps its OAuth2 provider settings in its own
                    # database; the client secret is the sops one below.
                    beszel = makeClient "beszel" {
                      displayName = "Beszel Dashboards";
                      callbackPath = "/api/oauth2-redirect";
                    };

                    # Link-only tiles: Kanidm lists only OAuth2 clients, so these exist
                    # to put a launcher on the apps page. Nothing logs in through them
                    # (no basicSecretFile; Kanidm generates an unused secret).
                    stash = makeClient "stash" {
                      displayName = "Stash";
                      domain = "domain";
                      callbackPath = "";
                    };
                    archerstash = makeClient "archerstash" {
                      displayName = "Archer Stash";
                      domain = "domain";
                      callbackPath = "";
                    };

                    # Container manager on feanor, LAN-only behind estel's Caddy.
                    komodo = makeClient "komodo" {
                      displayName = "Komodo Containers";
                      callbackPath = "/auth/oidc/callback";
                      preferShortUsername = true;
                    };

                    # Mitra's issuer is the client-specific Kanidm URL:
                    # https://<sso>/oauth2/openid/mitracal (not the Kanidm root).
                    mitracal = makeClient "mitracal" {
                      displayName = "Mitra Calendar";
                      callbackPath = "/auth/callback";
                      preferShortUsername = true;
                    };

                    monline = makeClient "monline" {
                      displayName = "Monline";
                      callbackPath = "/oidc/callback";
                    };

                    # Shown to everyone now; the redirect is the one the Jellyfin SSO
                    # plugin uses for a provider named "kanidm", ready for when Jellyfin
                    # itself is wired up (its secret is the sops one below).
                    jellyfin =
                      let
                        url = "https://${configVars.networking.subdomains.jellyfin}.${configVars.homeDomain}";
                      in
                      {
                        displayName = "Jellyfin";
                        # The SSO plugin builds the callback from the provider's name,
                        # and Kanidm matches it case-sensitively; the provider in
                        # Jellyfin is named "Kanidm".
                        originUrl = [
                          "${url}/sso/OID/redirect/Kanidm"
                          "${url}/sso/OID/redirect/kanidm"
                        ];
                        originLanding = url;
                        preferShortUsername = true;
                      };
                  }
                );
          };
        };

        # Kanidm's own read-only copies of the host's homelab-ssl secret (the
        # status page keeps the caddy-owned ones). Kanidm warns unless these are
        # readable only by its uid.
        sops.secrets."kanidm/tls-chain" = {
          key = "homelab-ssl/${config.networking.hostName}/cert";
          owner = "kanidm";
          mode = "0400";
        };
        sops.secrets."kanidm/tls-key" = {
          key = "homelab-ssl/${config.networking.hostName}/key";
          owner = "kanidm";
          mode = "0400";
        };

        # Open Kanidm's HTTPS port so estel's Caddy can proxy to it over the LAN.
        networking.firewall.allowedTCPPorts = [ configVars.networking.ports.tcp.kanidm ];

        # SOPS secret definitions
        sops.secrets."homelab/kanidm/admin-password" = {
          owner = "kanidm";
        };

        # Note: User passwords must be set via Kanidm web UI at https://${configVars.networking.subdomains.kanidm}.${configVars.homeDomain}
        # or via kanidm CLI after initial provisioning. Declarative passwordFile is not supported.
      }

      {
        # TubeArchivist's proxy reads its own copy, so keep its existing owner-only mode.
        sops.secrets = lib.listToAttrs (
          map
            (name: {
              name = clientSecretName name;
              value = {
                owner = "kanidm";
              }
              // lib.optionalAttrs (builtins.hasAttr name proxyClientDefinitions && name != "tubearchivist") {
                group = "keys";
                mode = "0440";
              };
            })
            (
              lib.filter (name: !builtins.elem name secretlessClients) (
                builtins.attrNames config.services.kanidm.provision.systems.oauth2
              )
            )
        );
      }

      {
        services.kanidm.provision.systems.oauth2 =
          lib.mapAttrs (_: image: { imageFile = image; }) clientIcons
          // lib.genAttrs inactiveClients (name: {
            imageFile = clientIcons.${name} or null;
            # No scope map: nobody may use it, so it is off every apps page.
            scopeMaps = lib.mkForce { };
          });
      }

      # Apps-page order. Kanidm lists a user's apps in creation order (its
      # list_applinks does no sorting) and has no categories, so the order is
      # imposed by creation: configVars.sso.appCategories gives the category
      # order, apps sort by display name within a category, uncategorised
      # clients go last. When that order changes (or on first run), every
      # client is deleted and re-created bare in order, then Kanidm restarts
      # so provisioning fills in the rest. Costs of a re-order: a few seconds
      # of SSO downtime, and every app's grants/refresh tokens are dropped, so
      # users pass through Kanidm (and may see a consent page) once per app.
      # Secrets survive because every client in use has a basicSecretFile;
      # the link-only Stash tiles just get new, unused ones.
      # (Deleting through provisioning, `present = false`, crashes it; see
      # inactiveClients above.)
      (
        let
          clients = config.services.kanidm.provision.systems.oauth2;
          lower = lib.toLower;
          byDisplayName =
            names: lib.sort (a: b: lower clients.${a}.displayName < lower clients.${b}.displayName) names;
          categorised = lib.concatMap (cat: byDisplayName (lib.filter (n: clients ? ${n}) cat.apps)) (
            configVars.sso.appCategories or [ ]
          );
          ordered = categorised ++ byDisplayName (lib.subtractLists categorised (lib.attrNames clients));
          # One line per client: name, kind, display name, landing URL.
          plan = lib.concatMapStringsSep "\n" (
            n:
            lib.concatStringsSep "\t" [
              n
              (if clients.${n}.public then "public" else "basic")
              clients.${n}.displayName
              clients.${n}.originLanding
            ]
          ) ordered;
          planFile = pkgs.writeText "kanidm-app-order" (plan + "\n");
          stateFile = "/var/lib/kanidm/.app-order"; # in the persisted state dir
        in
        lib.mkIf (configVars.sso ? appCategories) {
          systemd.services.kanidm-app-order = {
            description = "Re-create Kanidm OAuth2 clients in apps-page order when it changes";
            after = [ "kanidm.service" ];
            wants = [ "kanidm.service" ];
            wantedBy = [
              "kanidm.service"
              "multi-user.target"
            ];
            restartTriggers = [ planFile ];
            path = [
              config.services.kanidm.package
              pkgs.coreutils
              pkgs.diffutils
              config.systemd.package
            ];
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
              RuntimeDirectory = "kanidm-app-order";
              RuntimeDirectoryMode = "0700";
            };
            script = ''
              if cmp -s ${planFile} ${stateFile}; then
                echo "Apps-page order unchanged."
                exit 0
              fi
              export HOME="$RUNTIME_DIRECTORY"
              KANIDM_PASSWORD=$(< ${config.services.kanidm.provision.idmAdminPasswordFile})
              export KANIDM_PASSWORD
              kanidm login -D idm_admin >/dev/null

              # If anything below fails, provisioning (run by a Kanidm restart)
              # re-creates whatever is missing, just not in order; the order file
              # is not written, so the next start tries again.
              trap 'echo "re-ordering failed; restarting Kanidm to restore clients" >&2; systemctl --no-block restart kanidm.service' ERR

              echo "Apps-page order changed; re-creating clients in order."
              while IFS=$'\t' read -r name _ _ _; do
                kanidm system oauth2 delete "$name" -D idm_admin >/dev/null 2>&1 || true
              done < ${planFile}
              while IFS=$'\t' read -r name kind display landing; do
                if [ "$kind" = public ]; then
                  kanidm system oauth2 create-public "$name" "$display" "$landing" -D idm_admin >/dev/null
                else
                  kanidm system oauth2 create "$name" "$display" "$landing" -D idm_admin >/dev/null
                fi
                echo "  $name"
              done < ${planFile}
              kanidm logout -D idm_admin >/dev/null || true

              cp ${planFile} ${stateFile}
              # Provisioning runs as part of kanidm.service's start.
              systemctl --no-block restart kanidm.service
            '';
          };
        }
      )

      # Provisioning adds declared scope maps but never removes others, so a
      # client that was just disabled would keep its old ones. Strip them
      # after each start (as idm_admin, like provisioning itself).
      (lib.mkIf (inactiveClients != [ ]) {
        systemd.services.kanidm-inactive-clients = {
          description = "Remove scope maps from Kanidm clients of disabled services";
          # The CLI dials client.settings.uri, which is the *public* origin
          # (https://sso.<homeDomain>), so it hairpins out to bombadil and back
          # in through estel even though kanidm is on this very host. Ordering
          # after kanidm.service alone therefore is not enough: without
          # nss-lookup.target this loses the race on every boot with
          # "failed to lookup address information: Name or service not known".
          after = [
            "kanidm.service"
            "network-online.target"
            "nss-lookup.target"
          ];
          requires = [ "kanidm.service" ];
          wants = [ "network-online.target" ];
          wantedBy = [
            "kanidm.service"
            "multi-user.target"
          ];
          restartTriggers = inactiveClients;
          path = [
            config.services.kanidm.package
            pkgs.gawk
          ];
          # Correct ordering still cannot guarantee the whole hairpin path
          # (WAN -> bombadil -> estel -> WireGuard -> here) is carrying traffic
          # the instant nss-lookup.target is reached, so retry rather than
          # leaving the unit failed until the next manual start. Ten tries at
          # 30s covers ~5 minutes of post-boot settling.
          unitConfig = {
            StartLimitIntervalSec = "10min";
            StartLimitBurst = 10;
          };
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            Restart = "on-failure";
            RestartSec = "30s";
            User = "kanidm";
            Group = "kanidm";
            RuntimeDirectory = "kanidm-inactive-clients";
            RuntimeDirectoryMode = "0700";
          };
          script = ''
            export HOME="$RUNTIME_DIRECTORY"
            KANIDM_PASSWORD=$(< ${config.services.kanidm.provision.idmAdminPasswordFile})
            export KANIDM_PASSWORD
            kanidm login -D idm_admin >/dev/null
            for client in ${lib.escapeShellArgs inactiveClients}; do
              # "oauth2_rs_scope_map: <group>@<domain>: {...}"
              for group in $(kanidm system oauth2 get "$client" -D idm_admin |
                awk -F': ' '/^oauth2_rs_scope_map:/ { sub(/@.*/, "", $2); print $2 }'); do
                echo "$client: removing scope map for $group"
                kanidm system oauth2 delete-scope-map "$client" "$group" -D idm_admin
              done
            done
            kanidm logout -D idm_admin >/dev/null || true
          '';
        };
      })

      # Domain-wide settings that kanidm-provision cannot set and only the system
      # `admin` account may (idm_admin cannot even read them):
      #  - account recovery (the login page's "Recover Account" link), on exactly
      #    when services.kanidmSso.email is, since its links go out by mail;
      #  - display name and login-page logo, from nix-secrets (sso.branding,
      #    because they name the family), skipped until those exist there.
      #
      # Each run gives `admin` a fresh random password through kanidmd's
      # recover-account (the same mechanism the NixOS module uses for idm_admin),
      # logs in with it and applies the settings. Nothing else signs in as
      # admin; to use it by hand, recover it the same way:
      #   sudo -u kanidm kanidmd recover-account -c <server.toml> admin
      # (One unit for all of these: two units recovering `admin` at once would
      # race each other's passwords.)
      (
        let
          branding = configVars.sso.branding or null;
          recovery = lib.boolToString config.services.kanidmSso.email.enable;
          # The module's generated server.toml, as kanidm.service is started with.
          serverConfigFile = builtins.head (
            builtins.match ".* -c ([^ ]+).*" config.systemd.services.kanidm.serviceConfig.ExecStart
          );
        in
        {
          systemd.services.kanidm-domain-settings = {
            description = "Apply Kanidm domain settings (account recovery, display name, logo)";
            # `kanidm login` below dials the public origin (see the matching
            # note on kanidm-inactive-clients), so this needs name resolution
            # up, not just kanidm.service. Ordering only after kanidm.service
            # failed on every boot with "failed to lookup address information".
            after = [
              "kanidm.service"
              "network-online.target"
              "nss-lookup.target"
            ];
            requires = [ "kanidm.service" ];
            wants = [ "network-online.target" ];
            # Re-apply whenever Kanidm (re)starts, and when the settings change.
            wantedBy = [ "kanidm.service" ];
            restartTriggers = [
              recovery
            ]
            ++ lib.optionals (branding != null) [
              branding.displayName
              branding.image
            ];
            path = [
              config.services.kanidm.package
              pkgs.openssl
            ];
            # Retry for the same reason as kanidm-inactive-clients. Safe to
            # repeat: each attempt recovers `admin` to a fresh random password
            # and re-applies the same settings, so a partial run leaves
            # nothing behind that the next attempt cannot redo.
            unitConfig = {
              StartLimitIntervalSec = "10min";
              StartLimitBurst = 10;
            };
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
              Restart = "on-failure";
              RestartSec = "30s";
              User = "kanidm";
              Group = "kanidm";
              RuntimeDirectory = "kanidm-domain-settings";
              RuntimeDirectoryMode = "0700";
            };
            script = ''
              export HOME="$RUNTIME_DIRECTORY"
              KANIDM_RECOVER_ACCOUNT_PASSWORD=$(openssl rand -base64 36)
              export KANIDM_RECOVER_ACCOUNT_PASSWORD
              kanidmd scripting recover-account -c ${serverConfigFile} admin --from-environment >/dev/null

              KANIDM_PASSWORD=$KANIDM_RECOVER_ACCOUNT_PASSWORD
              export KANIDM_PASSWORD
              kanidm login -D admin >/dev/null
              kanidm system domain set-allow-account-recovery -D admin ${recovery}
            ''
            + lib.optionalString (branding != null) ''
              kanidm system domain set-displayname -D admin ${lib.escapeShellArg branding.displayName}
              kanidm system domain set-image -D admin ${branding.image}
            ''
            + ''
              kanidm logout -D admin >/dev/null || true
            '';
          };
        }
      )

      # Outgoing mail. kanidmd only queues messages (credential reset links);
      # kanidm-mail-sender polls the queue with a service account's API token
      # and relays them over SMTP. Only one sender may run, or mail is doubled.
      # See https://kanidm.github.io/kanidm/stable/email_setup.html
      (
        let
          tokenFile = "/var/lib/kanidm/mail-sender-token"; # in the persisted state dir
          smtpKeys = [
            "host"
            "port"
            "username"
            "password"
            "sendingDomain"
            "ssl"
          ];
          smtp = lib.genAttrs smtpKeys (key: config.sops.secrets."homelab/smtp/${key}".path);
          # Every value is quoted with jq's tojson, whose escapes are all valid
          # in a TOML basic string, so SMTP passwords need no special care.
          # homelab/smtp/ssl picks implicit TLS (smtps://, e.g. port 465) or
          # STARTTLS (smtp://, which the sender always makes TLS-required).
          writeConfig = pkgs.writeShellScript "kanidm-mail-sender-config" ''
            set -euo pipefail
            out="$RUNTIME_DIRECTORY/mail-sender.toml"
            ${lib.getExe pkgs.jq} -nr \
              --rawfile token ${tokenFile} \
              ${lib.concatMapStringsSep " " (key: "--rawfile ${key} ${smtp.${key}}") smtpKeys} \
              --arg name ${lib.escapeShellArg config.services.kanidmSso.email.displayName} \
              --arg url ${lib.escapeShellArg config.services.kanidm.server.settings.origin} \
              --arg replyTo ${lib.escapeShellArg configVars.email.user} \
              '
                def clean: gsub("^\\s+|\\s+$"; "");
                ($ssl | clean | ascii_downcase) as $s
                | (if ($s == "true" or $s == "1" or $s == "yes" or $s == "on") then "smtps" else "smtp" end) as $scheme
                | "token = \($token | clean | tojson)",
                  "instance_display_name = \($name | tojson)",
                  "instance_url = \($url | tojson)",
                  "mail_from_address = \("no-reply+sso@\($sendingDomain | clean)" | tojson)",
                  "mail_reply_to_address = \($replyTo | tojson)",
                  "mail_relay = \("\($scheme)://\($host | clean):\($port | clean)" | tojson)",
                  "mail_username = \($username | clean | tojson)",
                  "mail_password = \($password | clean | tojson)"
              ' > "$out.tmp"
            # Root-owned and read-only, as kanidm-mail-sender's startup checks want.
            chown root:kanidm-mail-sender "$out.tmp"
            chmod 0440 "$out.tmp"
            mv "$out.tmp" "$out"
          '';
        in
        lib.mkIf config.services.kanidmSso.email.enable {
          sops.secrets = lib.genAttrs (map (key: "homelab/smtp/${key}") smtpKeys) (_: { });

          users.users.kanidm-mail-sender = {
            isSystemUser = true;
            group = "kanidm-mail-sender";
          };
          users.groups.kanidm-mail-sender = { };

          # Creates the `mail-sender` service account, a member of only
          # idm_message_senders (as Kanidm's docs require), and issues its
          # read-write API token into tokenFile. Runs as idm_admin, like
          # provisioning. To replace the token, delete tokenFile and restart
          # kanidm-mail-sender; old tokens can be listed and revoked with
          #   kanidm service-account api-token status mail-sender -D idm_admin
          systemd.services.kanidm-mail-sender-setup = {
            description = "Create Kanidm's mail-sender service account and API token";
            # The CLI dials the public origin; see kanidm-inactive-clients.
            after = [
              "kanidm.service"
              "network-online.target"
              "nss-lookup.target"
            ];
            requires = [ "kanidm.service" ];
            wants = [ "network-online.target" ];
            path = [
              config.services.kanidm.package
              pkgs.jq
              pkgs.gnugrep
              pkgs.coreutils
            ];
            unitConfig = {
              StartLimitIntervalSec = "10min";
              StartLimitBurst = 10;
            };
            serviceConfig = {
              Type = "oneshot";
              RemainAfterExit = true;
              Restart = "on-failure";
              RestartSec = "30s";
              User = "kanidm";
              Group = "kanidm";
              UMask = "0077";
              RuntimeDirectory = "kanidm-mail-sender-setup";
              RuntimeDirectoryMode = "0700";
            };
            script = ''
              export HOME="$RUNTIME_DIRECTORY"
              KANIDM_PASSWORD=$(< ${config.services.kanidm.provision.idmAdminPasswordFile})
              export KANIDM_PASSWORD
              kanidm login -D idm_admin >/dev/null

              # The CLI reports most errors but still exits 0, so check results.
              if ! kanidm service-account get mail-sender -D idm_admin 2>/dev/null | grep -q '^name: mail-sender$'; then
                echo "Creating service account mail-sender"
                kanidm service-account create mail-sender "Mail Sender" idm_admins -D idm_admin
              fi
              if ! kanidm group list-members idm_message_senders -D idm_admin 2>/dev/null | grep -q '"mail-sender@'; then
                echo "Adding mail-sender to idm_message_senders"
                kanidm group add-members idm_message_senders mail-sender -D idm_admin
                kanidm group list-members idm_message_senders -D idm_admin | grep -q '"mail-sender@'
              fi
              if [ ! -s ${tokenFile} ]; then
                echo "Issuing mail-sender API token"
                token=$(kanidm service-account api-token generate mail-sender "kanidm-mail-sender" --readwrite -D idm_admin -o json | jq -r '.result // empty')
                if [ -z "$token" ]; then
                  echo "Could not generate an API token for mail-sender" >&2
                  exit 1
                fi
                printf '%s\n' "$token" > ${tokenFile}.tmp
                mv ${tokenFile}.tmp ${tokenFile}
              fi
              kanidm logout -D idm_admin >/dev/null || true
            '';
          };

          systemd.services.kanidm-mail-sender = {
            description = "Kanidm mail sender";
            after = [
              "kanidm-mail-sender-setup.service"
              "network-online.target"
              "nss-lookup.target"
            ];
            requires = [ "kanidm-mail-sender-setup.service" ];
            wants = [ "network-online.target" ];
            wantedBy = [ "multi-user.target" ];
            serviceConfig = {
              # "+": root reads the sops secrets and the token to write the config.
              ExecStartPre = "+${writeConfig}";
              # -c: the client config from services.kanidm.client (server URL).
              ExecStart = "${config.services.kanidm.package}/bin/kanidm-mail-sender -c /etc/kanidm/config -m %t/kanidm-mail-sender/mail-sender.toml";
              User = "kanidm-mail-sender";
              Group = "kanidm-mail-sender";
              RuntimeDirectory = "kanidm-mail-sender";
              RuntimeDirectoryMode = "0750";
              Restart = "always";
              RestartSec = "30s";
              NoNewPrivileges = true;
              PrivateTmp = true;
              ProtectSystem = "strict";
              ProtectHome = true;
              ProtectKernelTunables = true;
              ProtectKernelModules = true;
              ProtectControlGroups = true;
              RestrictSUIDSGID = true;
              LockPersonality = true;
            };
          };
        }
      )
    ]
  );
}
