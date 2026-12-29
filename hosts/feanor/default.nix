###############################################################################
#
#  Feanor - UGREEN DXP4800 Plus
#
#  Headless NAS replacing cirdan (Synology DSM). Intel Pentium Gold 8505,
#  4x SATA bays + 2x user M.2, 10GbE + 2.5GbE.
#
#  ---------------------------------------------------------------------------
#  Migration plan (cirdan -> feanor)
#  ---------------------------------------------------------------------------
#  Phase 1 (this file)   Base system, storage, Jellyfin native, Komodo for the
#                        hand-managed container layer.
#  Phase 2               Take over SMB serving from cirdan (done 2026-10-05:
#                        clients mount feanor-smb-shares.nix; the cirdan
#                        mounts were removed).
#  Phase 3               Move the remaining cirdan docker stacks into Komodo.
#  Phase 4               Retire Authentik. Kanidm runs alongside it throughout
#                        (hosts/common/optional/services/kanidm.nix is already
#                        written); services move over one at a time via the
#                        services.ssoProvider option, and Authentik dies with
#                        cirdan rather than being migrated onto feanor.
#  Phase 5               Transliterate the settled Komodo stacks into arion.
#
#  ---------------------------------------------------------------------------
#  Hardware prerequisites - do these BEFORE installing
#  ---------------------------------------------------------------------------
#  1. Disable the BIOS watchdog (Ctrl+F12 at POST). It reboots the box after
#     ~180s when UGOS is not answering, which will kill the installer.
#  2. Leave the factory UGOS SSD physically in place. The unit only boots from
#     that internal NVMe slot, so the NixOS bootloader goes into its ESP. A
#     BIOS boot-order change then restores the stock NAS if needed.
#  3. Fit the RAM upgrade before doing anything else. 8 GB will not carry
#     Jellyfin + the container stack.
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
  hostName = configVars.networking.subnets.feanor.name;

  # Data pool mount point (btrfs RAID1 across the SATA bays).
  dataRoot = "/silmaril";
in
{
  imports = [
    ######################## Every Host Needs This ############################
    ./hardware-configuration.nix

    ########################### Impermanence ##################################
    ./persistence.nix

    ######################### SMB / NFS / WebDAV ##############################
    ./shares.nix

    ####################### Borg + offsite sync ###############################
    ./backup.nix

    ################### cirdan data migration (retired) #######################
    # Removed 2026-10-11, exactly as the old note here instructed: cirdan is
    # powered off for good and the data is verified across. Comics 6.8G ->
    # 6.8G and docker 204G -> 205G matched; Family_Data held only .DS_Store
    # and @eaDir, both of which the sync excluded, so its 0 bytes on this side
    # was correct rather than a gap. Left in place the timer would have fired
    # nightly at 03:00 against a machine that no longer answers and tripped
    # systemd-failure-alert every morning.
    # ./cirdan-sync.nix
  ]
  ++ (map configLib.relativeToRoot [
    #################### Required Configs ####################
    "hosts/common/core"
    "hosts/common/optional/headless-server.nix"
    "hosts/common/optional/nas-status"

    #################### Hardware ####################
    "hosts/common/optional/io-latency-tuning.nix" # Keep reads responsive during writes

    #################### Host-specific Optional Configs ####################
    "hosts/common/optional/homelab-ca.nix" # Install homelab CA certificate
    "hosts/common/optional/homelab-status-page.nix"
    "hosts/common/optional/services/homelab-beszel-agent.nix"
    "hosts/common/optional/services/agent-target.nix" # SSH account for the homelab's agents
    "hosts/common/optional/services/cbz-summary-batch-target.nix" # SSH account for barliman's CBZ batch
    "hosts/common/optional/services/kanidm.nix"
    "hosts/common/optional/services/docker.nix"
    "hosts/common/optional/services/docker/podfetch.nix"
    "hosts/common/optional/services/docker/autocaliweb.nix"
    "hosts/common/optional/services/docker/tubearchivist.nix"
    "hosts/common/optional/services/docker/komodo.nix"
    "hosts/common/optional/services/docker/mitracal.nix"
    "hosts/common/optional/services/docker/monline.nix"
    "hosts/common/optional/services/docker/open-resume.nix"
    "hosts/common/optional/services/audiobookshelf.nix"
    "hosts/common/optional/services/immich.nix"
    "hosts/common/optional/services/jellyfin.nix"
    "hosts/common/optional/services/kavita.nix"
    "hosts/common/optional/services/navidrome.nix"
    "hosts/common/optional/services/n8n" # webhooks public via estel, editor LAN-only
    "hosts/common/optional/services/n8n/workflows/bouncie-hubitat.nix"
    "hosts/common/optional/services/n8n/workflows/slack-alerts.nix"
    "hosts/common/optional/services/comin.nix" # follows this repo's main branch from GitHub and switches to it
    "hosts/common/optional/services/openssh.nix"
    "hosts/common/optional/services/syncthing.nix"
    "hosts/common/optional/services/systemd-failure-pushover.nix"
    "hosts/common/optional/services/work-block.nix"
    "hosts/common/optional/foreign-binaries.nix"

    #################### Users to Create ####################
    "home/${configVars.username}/persistence/feanor.nix"
    "hosts/common/users/${configVars.username}"
  ]);

  networking.hostName = hostName;

  ############################# Hardware ######################################
  # hardware.ugreenNas is a NixOS module auto-imported from modules/nixos/ugreen-nas.nix;
  hardware.ugreenNas.enable = true;

  # Temporary - Use newest immich until the python dependency issue is fixed
  # openexr: Use master/bleeding version which has the postPatch fix for
  # cmake.targets -> build.targets (NixOS/nixpkgs master already includes this).
  # This allows immich-ml to build successfully with scikit-build-core >= 1.0.2.
  # Once stable (26.11) is rebased with this fix or bumps openexr version,
  # check the postPatch and remove this override if the fix is present.
  services.immich.package = pkgs.bleeding.immich;

  # diskiomon lights up bay LEDs on I/O and monitors SMART health
  # even without knowing interface names
  hardware.ugreenNas.leds.enable = true;
  hardware.ugreenNas.leds.diskiomon.enable = true;

  # netdevmon colours the network LED by link speed and gateway reachability.
  # TODO: confirm NIC interface names once the hardware is in hand.
  # The 10GbE is expected to be an Aquantia/Marvell atlantic device; the
  # 2.5GbE a Realtek RTL8125 (r8169).  Set interface and flip enable to
  # true once confirmed:
  # hardware.ugreenNas.leds.netdevmon.enable = true;
  #
  # replace with confirmed 10GbE interface
  # hardware.ugreenNas.leds.netdevmon.interface = "enp2s0";

  # Alder Lake UHD iGPU: Jellyfin transcode load shows up in Beszel.
  services.homelab-beszel-agent.enableIntelGpu = true;

  ############################## Storage ######################################
  #
  # The data pool is btrfs RAID1 (see hardware-configuration.nix for the disk
  # layout and the two-phase build). 33 TB usable while cirdan still holds a
  # copy, 46 TB once its last drive is folded in.
  #
  # Monthly scrub is the backstop for cold data that RAID1's checksum-on-read
  # doesn't catch (data nobody accesses regularly). Active data is protected by
  # BTRFS self-healing from the RAID1 mirror on every read, so monthly is
  # sufficient. Each scrub takes ~5-6 hours at this pool size.

  services.btrfs.autoScrub = {
    enable = true;
    interval = "monthly";
    fileSystems = [ dataRoot ];
  };

  ########################## I/O responsiveness ###############################
  #
  # The problem this solves, as seen on cirdan: streaming a show while an *arr
  # import lands a 20 GB file makes Jellyfin stutter for 10-15 minutes. That
  # is a scheduling failure, not a throughput one - see the long explanation
  # in hosts/common/optional/io-latency-tuning.nix.
  #
  # The writer here is smbd (durin's Radarr/Sonarr push over SMB) and the
  # reader is Jellyfin reading locally, so the weights can be lopsided.

  services.ioLatencyTuning = {
    enable = true;
    ioPriorities = {
      jellyfin = 1000; # 10x default: never starve a stream
      immich-server = 200;
      samba-smbd = 50; # bulk imports yield to everything above
      nfs-server = 50;
    };
  };

  ############################### Immich ######################################
  #
  # Service settings (unstable module/package, proxy trust, iGPU) live in
  # hosts/common/optional/services/immich.nix.
  #
  # The originals belong on the pool and the Postgres database on the NVMe
  # (/var/lib/postgresql) - databases on btrfs HDDs are the worst case for
  # copy-on-write fragmentation, and nodatacow would fix that only by
  # disabling checksums, which is the whole reason we chose btrfs.
  #
  # mediaLocation mirrors the container's UPLOAD_LOCATION, so the
  # upload/{upload,profile,backups} paths in backup.nix line up. Immich
  # (>= 1.136) rewrites the stored file paths on startup when it notices the
  # location moved from the container's /usr/src/app/upload.
  services.immich.mediaLocation = "${dataRoot}/immich/upload";

  ############################## Syncthing ####################################

  # Service settings live in hosts/common/optional/services/syncthing.nix.
  #
  # Access gates on the Syncthing tree. `datadat` is the limited-access group:
  # only syncthing itself, humans, and services explicitly cleared for limited
  # material (kavitan, via the datadat SMB login) may read gated folders.
  #   - Parents are 0751: traversable by any service configured with a full
  #     path (e.g. autocaliweb -> Library/Calibre), listable only by datadat,
  #     so even folder names stay hidden from other services.
  #   - Private/ and the game-save folders are 0750: no access outside datadat.
  # Modes below the gates do not matter. Syncthing has ignorePerms on, so it
  # never fights these, and tmpfiles reapplies them every boot.
  systemd.tmpfiles.rules = [
    "d ${dataRoot}/syncthing                         0751 syncthing datadat -"
    "d ${dataRoot}/syncthing/Sync                    0751 syncthing datadat -"
    "d ${dataRoot}/syncthing/Sync/Library            0751 syncthing datadat -"
    "d ${dataRoot}/syncthing/Sync/Library/Private    0750 syncthing datadat -"
    "d ${dataRoot}/syncthing/Sync/Ludusavi           0750 syncthing datadat -"
    "d ${dataRoot}/syncthing/Sync/DeckyCloudSaves    0750 syncthing datadat -"
    # General-access folder shared with services through the `media` group;
    # setgid so everything created below inherits it.
    "d ${dataRoot}/syncthing/Sync/Library/Calibre    2775 syncthing media -"
    # Syncthing drop folder that autocaliweb ingests from. Uses a custom
    # marker file (folder markerName) instead of .stfolder/, whose .txt file
    # the recursive ingest watcher would otherwise import as a "book".
    "d ${dataRoot}/syncthing/Sync/AutoCaliWebAutoUploads         2775 syncthing media -"
    "f ${dataRoot}/syncthing/Sync/AutoCaliWebAutoUploads/.stmarker 0644 syncthing media -"
    "d ${dataRoot}/stacks 0770 root root -"
  ];

  # Second lock for native general-audience services: even if one is ever
  # added to datadat by mistake, systemd hides the limited tree from it.
  systemd.services.jellyfin.serviceConfig.InaccessiblePaths = [
    "-${dataRoot}/syncthing/Sync/Library/Private"
  ];

  # Syncthing writes into general-access folders that services (autocaliweb)
  # also write, so it joins `media` and creates files group-writable. Gated
  # folders stay protected by their 0750 parents, not by file modes.
  users.users.syncthing.extraGroups = [ "media" ];
  # The syncthing module makes dataDir the user's home (createHome), and NixOS
  # re-applies homeMode on every activation - default 700, which would undo
  # the 0751 gate below and lock out the datadat SMB share.
  users.users.syncthing.homeMode = "751";
  systemd.services.syncthing.serviceConfig.UMask = "0002";

  services.syncthing = {
    # Literal rather than config.users.groups.datadat.name: syncthing's module
    # defines a user, so reading users.groups here is a cycle.
    group = "datadat";
    dataDir = "${dataRoot}/syncthing";
  };

  ############################ Container services #############################
  # Modules live in hosts/common/optional/services/docker/; only where their
  # bulk data goes is feanor-specific.

  # Fresh install, not a migration from cirdan: subscriptions were re-added by
  # hand and cirdan's database and downloads were deliberately left behind.
  services.podfetch.podcastsDir = "${dataRoot}/podcasts";
  # Web login via Kanidm; existing `tdoggett` PodFetch user is matched by
  # preferred_username and keeps its password for GPodder clients.
  services.podfetch.useKanidm = true;

  # Fixed so containers can be given it as PGID (996 is what NixOS had
  # already allocated here, so pinning it renumbers nothing).
  users.groups.media.gid = 996;

  # Runs as its own `autocaliweb` user but in the general-access `media`
  # group; the library is a Syncthing folder kept group-writable for `media`
  # (see the Syncthing section). The image's default UMASK is 0002, so files
  # it creates stay group-writable too.
  # Config was copied from cirdan (2026-10-03, stack stopped first); never
  # run a second instance against the same Syncthing-shared library.
  services.autocaliweb = {
    libraryDir = "${dataRoot}/syncthing/Sync/Library/Calibre/Library";
    ingestDir = "${dataRoot}/syncthing/Sync/AutoCaliWebAutoUploads";
    group = "media";
  };

  # Migrated from cirdan 2026-10-03 (stack stopped; es/, cache/ and the Redis
  # dump.rdb copied into /var/lib); never run a second copy against this index.
  services.tubearchivist.mediaDir = "${dataRoot}/tubearchivist/media";
  # Log in through Kanidm (oauth2-proxy on estel passes the username).
  services.tubearchivist.forwardAuth.enable = true;

  # Navidrome moved from estel 2026-10-06 with its database (users, playlists,
  # play history); it stores track paths relative to the library root.
  services.navidrome.settings.MusicFolder = "${dataRoot}/music";

  # Audiobookshelf moved from estel 2026-10-05 (state copied with it stopped).
  # Its database stored the libraries' estel SMB paths; those were rewritten
  # to the local ones (Audiobooks: Syncthing Family/Audiobooks/Audiobooks,
  # Podcasts: ${dataRoot}/music/Podcasts), keeping item ids and so every
  # user's listening progress. It downloads new podcast episodes itself.

  # Kavita (general comics) and Kavitan (limited-access library) moved from
  # estel 2026-10-05, configs copied with both stopped. Kavitan's database
  # holds the Kavita+ licence (tied to its install id), so keep that database
  # rather than starting fresh. Kavitan reads the datadat-gated Syncthing
  # folder; kavita.nix puts it in the datadat group.
  # Kavitan's library paths in its database still say /var/lib/kavitan-library
  # (estel's old local copy), so that path is bind-mounted from the Syncthing
  # folder instead of rewriting the database. Read-only: Syncthing owns it.
  fileSystems."/var/lib/kavitan-library" = {
    device = "${dataRoot}/syncthing/Sync/Library/Private";
    fsType = "none";
    options = [
      "bind"
      "ro"
      "nofail"
      "x-systemd.requires-mounts-for=${dataRoot}/syncthing"
    ];
  };

  ################################# n8n #######################################
  #
  # Service and provisioning: hosts/common/optional/services/n8n/. Nothing
  # here is host-specific: the Maker API instance comes from sops
  # (hubitat/maker_api/*); vehicles (Bouncie IMEI -> Hubitat device) and the
  # home geo-zone name from configVars.vehicles / configVars.locations
  # (nix-secrets).
  #
  # Kanidm login through the community n8n-oidc hook (see the n8n module
  # header); password login stays available.
  services.n8n.declarative.oidc.enable = true;
  # Free registered-Community licence (folders, debug in editor, custom
  # execution data).
  services.n8n.declarative.registrationKeySecret = "homelab/n8n/registration-key";
  # Triaged Slack alerts: published to ntfy, and read aloud on the office
  # speaker during working hours (the speaker must be allowed in the Maker
  # API app). The sender, the work Mac's Slack triage, already leaves the
  # spoken text out during meetings and time off; the hours here are a
  # second check.
  services.n8n.slackAlerts.hubitat.deviceId = 653;
  # One-shot "tell me when the car starts its next trip" (armed by Hermes on
  # barliman): announced on the same office speaker and on ntfy.
  services.n8n.bouncieHubitat.tripWatch = {
    enable = true;
    speaker.deviceId = 653;
  };

  ######################## Container Layer (Komodo) ###########################
  #
  # Komodo was chosen over Portainer and Dockge because it is the only one of
  # the three with native OIDC in its free build (Dockge has none by design;
  # Portainer gates full OIDC behind Business Edition), and because it keeps
  # every stack as a plain compose.yaml on disk - which is what makes the
  # eventual move to arion a transliteration rather than a database export.
  #
  # Core + MongoDB run in arion, Periphery natively (docker/komodo.nix, set
  # up 2026-10-06). Even with OIDC in front of it, this stays off the public
  # Internet - a container manager is root-equivalent on the host - so estel's
  # Caddy serves it over HTTPS to LAN clients only.
  services.komodo.stacksDir = "${dataRoot}/stacks"; # the @stacks subvolume

  # The shared docker.nix publishes an unauthenticated, root-equivalent
  # Docker API on 0.0.0.0:2375 by default. Tolerable elsewhere; not on the
  # box holding every photo we own.
  virtualisation.dockerTcpApi.enable = false;

  ############################## SSO / Kanidm #################################
  #
  # Kanidm runs here so SSO survives the eventual retirement of cirdan without
  # any data migration. Public ingress follows the same path as every other
  # homelab service: bombadil → (WireGuard) → estel Caddy → feanor LAN IP.
  # No WireGuard changes needed; estel already has LAN connectivity to feanor.
  #
  # Before rebuilding, ensure feanor's age key can decrypt in nix-secrets:
  #   - all homelab/kanidm/* secrets
  #   - homelab-ssl/feanor/{cert,key} (Kanidm's TLS cert; see kanidm.nix)
  services.kanidmSso.enable = true;

  # Services here that log in through Kanidm's native OIDC (others choose
  # their provider in their own module options).
  services.ssoProvider.kavita = "kanidm-oidc";
  services.ssoProvider.kavitan = "kanidm-oidc";

  ############################### Network #####################################
  #
  # Public services reach the Internet via bombadil → estel (WireGuard).
  # Feanor itself is NOT a WireGuard peer; estel reaches it over the LAN.

  # No NetworkManager here. It is the right tool for a laptop that roams
  # between networks; on a headless box with two fixed ethernet ports it just
  # drags in wpa_supplicant (NetworkManager force-enables networking.wireless
  # unless the iwd backend is selected - which is the only reason estel gets
  # away with setting both).
  #
  # TODO: confirm interface names on the real hardware. Expect the 10GbE to be
  # an Aquantia part (atlantic driver) and the 2.5GbE a Realtek RTL8125
  # (r8169). Give feanor a DHCP reservation on the router so its address
  # matches configVars.networking.subnets.feanor.ip.
  networking.useDHCP = lib.mkDefault true;
  # Keep the reserved address when another device claims it. By default dhcpcd
  # gives it up and declines it, and the router then hands out a different one
  # for a day (2026-12-28: a mesh access point claimed it, and nothing could find
  # feanor). Still plain DHCP: the address comes from the router's reservation.
  networking.dhcpcd.extraConfig = "arp_persistdefence";
  networking.enableIPv6 = true;

  # Firewall stays on: nothing is port-forwarded to this machine.
  networking.firewall.enable = true;

  ############################### Alerting ####################################

  services.systemd-failure-alert.additional-services = [
    "docker"
    "immich-machine-learning"
    "immich-server"
    "jellyfin"
    "jellyfin-backup"
    "postgresql"
    "smartd"
  ];

  ########################### Automatic Upgrades ##############################
  #
  # Schedule and flags come from hosts/common/optional/headless-server.nix.
  #
  # allowReboot is off during bring-up: with root being wiped every boot, an
  # unattended 4am reboot is a bad time to discover a missing persistence
  # entry. Once the container layer has settled and persistence is proven,
  # flip it on with the rebootWindow below - an Internet-facing box that never
  # reboots is quietly accumulating unpatched kernel and openssl CVEs.

  system.autoUpgrade.allowReboot = false;
  system.autoUpgrade.rebootWindow = {
    lower = "04:00";
    upper = "05:00";
  };

  environment.systemPackages = with pkgs; [
    btrfs-progs
    curl
    git
    htop
    rsync
    samba
    tree
    wget
  ];

  services.fail2ban.enable = false; # No direct SSH from outside.

  # Jellyfin's database was migrated from cirdan with its media paths
  # unchanged, so those Synology paths must keep resolving here. Bind mounts
  # are the no-risk option; rewriting paths inside Jellyfin's database would
  # let these go.
  fileSystems."/volume1/Jellyfin" = {
    device = "${dataRoot}/jellyfin";
    fsType = "none";
    options = [
      "bind"
      "nofail"
      "x-systemd.requires-mounts-for=${dataRoot}/jellyfin"
    ];
  };
  fileSystems."/volumeUSB2/usbshare/docker/tubearchivist/media" = {
    device = "${dataRoot}/tubearchivist/media";
    fsType = "none";
    options = [
      "bind"
      "ro" # TubeArchivist owns these files; Jellyfin only reads them
      "nofail"
      "x-systemd.requires-mounts-for=${dataRoot}/tubearchivist/media"
    ];
  };

  # `nas-status` terminal dashboard, advertised in the SSH login message.
  services.nasStatus = {
    enable = true;
    # The pool root is not itself mounted (its subvolumes are), so point at one.
    poolPath = "${dataRoot}/jellyfin";
    poolLabel = dataRoot;
    mounts = [
      "/"
      "/nix"
      "/persist"
      "/boot"
    ];
    jobs = [
      "borgbackup-job-local.service"
      "rclone-offsite.service"
      "btrfs-scrub-silmaril.service"
      "postgresqlBackup-podfetch.service"
      "jellyfin-backup.service"
      "cirdan-sync.service"
    ];
  };

  # Links on this host's homelab status page.
  services.homelab-status-page.localServices = [
    "immich"
    "jellyfin"
  ];

  system.stateVersion = "26.05";

  # Production, but also the staging area for new services: agents may try a
  # change here on testing-<hostname> before its PR (git_test_deploy, in
  # home/tdoggett/common/optional/services/hermes-git-publish.nix, which
  # refuses changes to kanidm's provisioning).

  # SSH account for the homelab's agents (from barliman's agent-worker).
  # datadat: read access to the limited-access library (granted 2026-12-03 for
  # the manga ingest). Private/ is syncthing:datadat 0750, so this reads but
  # can't write; placing files in the library stays a step the owner approves.
  # This covers everything in that tier on feanor, not just Manga: drop it
  # again once the ingest no longer needs it.
  services.agent-target.allowLimitedAccess = true;
  services.agent-target.groups = [
    "datadat"
    "systemd-journal"
  ];
  # Where agents write finished work bound for the Syncthing library. Same
  # subvolume as Sync/, so the owner's final mv is a rename, but outside it,
  # so nothing syncs until the owner moves it in.
  services.agent-target.writablePaths = [ "/silmaril/syncthing/agent-inbox" ];

  # The account barliman's cbz-summary-batch copies library books and sidecars through,
  # and a .kavitaignore for its sidecar folders in each of Kavitan's manga libraries
  # (the folders its database lists, through the writable path, not the bind;
  # the list itself is in nix-secrets).
  services.cbz-summary-batch-target = {
    enable = true;
    allowFrom = [ configVars.networking.subnets.barliman.ip ];
    kavitaIgnore = {
      folders = map (f: "${dataRoot}/syncthing/Sync/Library/Private/${f}") (
        configVars.libraries.kavitanManga or [ ]
      );
      user = "syncthing";
      group = "datadat";
    };
  };
}
