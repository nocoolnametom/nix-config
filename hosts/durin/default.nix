###############################################################################
#
#  Durin - replacement for Bert
#  Copy/adapted from `hosts/bert/default.nix`.
#
###############################################################################

{
  inputs,
  pkgs,
  lib,
  configLib,
  config,
  configVars,
  ...
}:
let
  stashPath = "/arkenstone/stash";
in
{
  imports = [
    # Hardware config: replace with a copy of the correct hardware-configuration.nix
    ./hardware-configuration.nix

    # Persistence (adjust as needed)
    ./persistence.nix

    ############################ Lanzaboote ###################################
    inputs.lanzaboote.nixosModules.lanzaboote # Must also use the config below
  ]
  ++ (map configLib.relativeToRoot [
    "hosts/common/core"

    # Lanzaboote Secure Bootloader (like estel)
    "hosts/common/optional/lanzaboote.nix"

    # Homelab SSL and status page
    "hosts/common/optional/homelab-ca.nix" # Install homelab CA certificate
    "hosts/common/optional/homelab-status-page.nix" # Homelab status page
    "hosts/common/optional/services/homelab-beszel-agent.nix" # Homelab Beszel monitoring agent
    "hosts/common/optional/services/agent-target.nix" # SSH account for the homelab's agents

    # GPG Agent with SSH support
    "hosts/common/optional/gpg-agent.nix"

    # Copy the same optional service modules as bert; enable/disable as you prefer
    "hosts/common/optional/services/deluge.nix"
    "hosts/common/optional/services/deluge-proton-vpn.nix" # Deluge confined to a Proton WireGuard netns
    "hosts/common/optional/services/flood.nix"
    "hosts/common/optional/services/miniflux.nix"
    "hosts/common/optional/services/nzbget.nix"
    "hosts/common/optional/services/nzbhydra.nix"
    "hosts/common/optional/services/oauth2-proxy.nix"
    "hosts/common/optional/services/comin.nix" # follows this repo's main branch from GitHub and switches to it
    "hosts/common/optional/services/openssh.nix"
    "hosts/common/optional/services/radarr.nix"
    "hosts/common/optional/services/sonarr.nix"
    "hosts/common/optional/services/stash.nix"
    "hosts/common/optional/services/systemd-failure-pushover.nix"
    "hosts/common/optional/services/whisparr.nix"
    "hosts/common/optional/services/whisparr-eros.nix"
    "hosts/common/optional/services/work-block.nix"
    "hosts/common/optional/direnv.nix"
    "hosts/common/optional/dns-over-tls.nix" # TODO: band-aid for DNS failures — investigate root cause and remove
    "hosts/common/optional/foreign-binaries.nix"

    # Create per-user persistence entry for durin
    "home/${configVars.username}/persistence/durin.nix"
    "hosts/common/users/${configVars.username}"
  ]);

  # We've already set up our own measured boot with signing keys
  boot.lanzaboote.measuredBoot.enable = false;

  # Native OIDC login through Kanidm (Authentik retires with cirdan).
  services.ssoProvider.miniflux = "kanidm-oidc";

  # Miniflux has write errors trying to connect to Postgresql
  # Easiest right now to just turn it off
  services.miniflux.enable = false;

  # Homelab Beszel monitoring - filesystems and GPU auto-detected
  # services.homelab-beszel-agent = { };

  # Send alerts on systemd service failures
  services.systemd-failure-alert.additional-services = [
    "deluged"
    "delugeweb"
    "flood"
    # "miniflux"
    "nzbget"
    "nzbhydra2"
    "oauth2-proxy-delugeweb"
    "oauth2-proxy-flood"
    "oauth2-proxy-nzbget"
    "oauth2-proxy-nzbhydra"
    "oauth2-proxy-radarr"
    "oauth2-proxy-sonarr"
    "oauth2-proxy-stashvr"
    "radarr"
    "sonarr"
    "stash"
    "stash-vr-local"
    "stash-vr-external"
    "whisparr"
    "whisparr-eros"
    "work-block"
  ];

  # Keep persistence off by default; enable if this machine will hold data
  environment.persistence."${configVars.persistFolder}".enable = lib.mkForce false;

  # Stash service configuration
  users.users.${config.services.stash.user}.extraGroups =
    lib.optionals config.services.nzbget.enable
      [
        config.services.nzbget.group
        "media"
      ];

  # Stash VR helper configuration - multiple instances
  services.stash.vr-helper.enable = true;
  services.stash.vr-helper.hosts.external.stashUrl =
    "https://${configVars.networking.subdomains.stash}.${configVars.domain}";
  services.stash.vr-helper.hosts.external.port = configVars.networking.ports.tcp.stashvr;

  # Stash library paths configuration
  #
  # NOTE: the upstream module's ExecStartPre only writes /var/lib/stash/config.yml
  # when that file does not already exist, so edits here are silently ignored on a
  # host where Stash has already run. After changing this list, also apply it at
  # runtime with the `configureGeneral` GraphQL mutation (it replaces the whole
  # list, and uses camelCase excludeVideo/excludeImage).
  services.stash.settings.stash =
    let
      regularPaths = paths: map (path: { inherit path; }) paths;
      imageOnlyPaths =
        paths:
        map (path: {
          inherit path;
          excludevideo = true;
        }) paths;
      videoOnlyPaths =
        paths:
        map (path: {
          inherit path;
          excludeimage = true;
        }) paths;
    in
    (regularPaths [
      "${stashPath}/library/needswork"
    ])
    ++ (imageOnlyPaths [
      "${stashPath}/library/images"
    ])
    ++ (videoOnlyPaths [
      "${stashPath}/library/anime"
      # Whisparr-Eros owns this directory: it imports and lays out scenes here
      # itself, so Stash should scan it but never reorganize it.
      "${stashPath}/library/scenes"
      "${stashPath}/library/unorganized"
      "${stashPath}/library/videos"
      "${stashPath}/library/vr"
    ]);
  services.stash.settings.blobs_path = "${stashPath}/blobs";
  services.stash.settings.cache = "${stashPath}/cache";
  services.stash.settings.database = "${stashPath}/db/stash-go.sqlite";
  services.stash.settings.generated = "${stashPath}/generated";
  services.stash.settings.plugins_path = "${stashPath}/plugins";
  services.stash.settings.scrapers_path = "${stashPath}/scrapers";

  # Authorized keys: copy/replace the pubkey file if needed
  users.users.${configVars.username}.openssh.authorizedKeys.keyFiles = [
    ./stash-conversion.pub
  ];

  # Networking basics - update IPs and names for durin
  networking = {
    hostName = "durin";
    networkmanager.enable = true;
    enableIPv6 = true;
    firewall.enable = false;
    firewall.allowedTCPPorts = [
      80
      443
      configVars.networking.ports.tcp.remoteSsh
      configVars.networking.ports.tcp.localSsh
    ];
    firewall.allowedUDPPorts = [ 443 ];
    firewall.allowPing = true;
  };

  boot.tmp.cleanOnBoot = true;
  boot.tmp.useTmpfs = true;

  environment.systemPackages = with pkgs; [
    fuse
    glibcLocales
    nodejs
    p7zip
    yt-dlp
    samba
    screen
    unrar
    unzip
    neovim
    wget
    chromium
  ];

  # Flood secrets placeholder
  sops.secrets.flood-user = { };
  sops.secrets.flood-pass = { };
  sops.templates."flood.env".content = ''
    FLOOD_OPTION_DEUSER="${config.sops.placeholder.flood-user}"
    FLOOD_OPTION_DEPASS="${config.sops.placeholder.flood-pass}"
  '';

  services.flood.host = "0.0.0.0";
  systemd.services.flood.serviceConfig.EnvironmentFile = config.sops.templates."flood.env".path;

  # Example storage mounts - adjust to durin's disks
  services.nzbhydra2.dataDir = "/arkenstone/nzbhydra2";
  services.whisparr-eros.dataDir = "/arkenstone/whisparr-eros";

  # Set up media directories with correct permissions for shared access
  # The 2775 mode sets setgid bit so new files inherit the media group
  systemd.tmpfiles.rules = [
    "d /arkenstone/deluge 2775 deluge media -"
    "d /arkenstone/deluge/torrents 2775 deluge media -"
    "d /arkenstone/deluge/Downloads 2775 deluge media -"
    "d /arkenstone/deluge/Finished 2775 deluge media -"
    "d /arkenstone/nzbget 2775 nzbget media -"
    "d /arkenstone/nzbget/dest 2775 nzbget media -"
    "d /arkenstone/nzbget/nzb 2775 nzbget media -"
    "d /arkenstone/nzbget/scripts 2775 nzbget media -"
    # Landing dir for the "schematics" NZBGet category, which Whisparr-Eros
    # imports from. Deliberately outside the Stash library so Stash doesn't
    # index the raw download before Eros has organised it.
    "d /arkenstone/nzbget/dest/schematics 2775 nzbget media -"
    # Whisparr-Eros root folder and recycle bin. The recycle bin lives outside
    # the Stash library so deleted scenes aren't re-scanned as new content.
    "d /arkenstone/stash/library/scenes 2775 whisparr-eros media -"
    "d /arkenstone/whisparr-eros/recyclebin 2775 whisparr-eros media -"
    # StashApp needs write access to delete files in the stash library
    "d /arkenstone/stash/library/scenes 2775 tdoggett media -"
    # Add any other download/media directories that need shared access
  ];

  # Studio folders Stash creates are owned by stash's own group, so a member of
  # media (the conversion upload from smeagol) cannot create a file in them.
  # setgid plus group media is the same rule as the download directories above;
  # new folders inherit it. Directories only: a recursive mode would mark every
  # video executable. Skipped when the library disk is not mounted, so this
  # does not create the tree on the root disk.
  systemd.services.stash-library-access = {
    description = "Give the media group write access to Stash library directories";
    wantedBy = [ "multi-user.target" ];
    after = [ "local-fs.target" ];
    before = [ "stash.service" ];
    path = with pkgs; [
      findutils
      coreutils
    ];
    serviceConfig = {
      Type = "oneshot";
      ConditionPathIsMountPoint = "/arkenstone";
    };
    script = ''
      find /arkenstone/stash/library -xdev -type d -exec chgrp media {} + -exec chmod 2775 {} +
    '';
  };

  services.fail2ban.enable = false;

  # Links on this host's homelab status page.
  services.homelab-status-page.localServices = [
    "delugeweb"
    "flood"
    "miniflux"
    "nzbget"
    "nzbhydra"
    "pinchflat"
    "radarr"
    "sonarr"
    "stash"
    "stashvr"
    "whisparr"
    "whisparr-eros"
  ];

  system.stateVersion = "26.05";

  # Root password placeholder (keep, remove, or replace as you prefer)
  users.users.root.initialHashedPassword = "";

  # SSH account for the homelab's agents (from barliman's agent-worker).
  # media: the downloads under /arkenstone/deluge are deluge:media and
  # group-writable, which is what moving finished downloads needs. No staging
  # directory (writablePaths) yet: /arkenstone isn't mounted at the moment,
  # and tmpfiles would create it on the root disk instead.
  services.agent-target.groups = [
    "media"
    "systemd-journal"
  ];
}
