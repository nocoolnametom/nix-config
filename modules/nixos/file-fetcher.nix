###############################################################################
#
#  file-fetcher: declaratively fetched (and hand-placed) files, kept out of
#  the Nix store and published as symlinks.
#
#  For large artifacts (model weights, datasets) that should be declared in
#  Nix but not live in /nix/store: building them into the store makes every
#  deploy wait on the download, fails the whole deploy when one URL does, and
#  re-downloads anything garbage-collected after being switched off.
#
#  Each entry is either:
#    - downloaded (url + sha256): fetched after boot by file-fetcher.service,
#      which does not block a switch, verified, and stored by content as
#      <stateDir>/blobs/<sha256>/<fileName>. A rename or a second link name
#      never downloads again; seedFrom offers existing copies to verify and
#      copy instead. Entries no longer declared are moved to
#      <stateDir>/trash/ on the next run, restored from there (without a
#      download) if declared again, and deleted after trashRetentionDays.
#    - local (path): a file placed by hand. Only linked, never downloaded,
#      moved or deleted, and it may not live inside <stateDir> (asserted).
#
#  Links are created only once their target exists and (for downloads) has
#  passed verification, so consumers never see partial files. The service only
#  ever removes symlinks it created itself, and files inside <stateDir>.
#
###############################################################################

{
  config,
  lib,
  pkgs,
  ...
}:
let
  inherit (lib)
    mkEnableOption
    mkOption
    mkIf
    types
    literalExpression
    ;
  cfg = config.services.file-fetcher;

  # Accepts lowercase or uppercase hex, SRI ("sha256-...") or Nix base32, and
  # returns lowercase hex, which is what sha256sum prints.
  normalizeSha256 =
    h:
    if builtins.match "[0-9a-fA-F]{64}" h != null then
      lib.toLower h
    else
      builtins.convertHash {
        hash = h;
        hashAlgo = "sha256";
        toHashFormat = "base16";
      };

  fileModule =
    { name, config, ... }:
    {
      options = {
        url = mkOption {
          type = types.nullOr types.str;
          default = null;
          description = "URL to download from. Exactly one of url and path must be set.";
        };
        path = mkOption {
          type = types.nullOr types.str;
          default = null;
          example = "/srv/models/manual/model.safetensors";
          description = ''
            Absolute path of a file placed by hand. It is linked but never
            downloaded, moved or deleted; while it is missing, its links are
            withheld and the service logs a warning.
          '';
        };
        sha256 = mkOption {
          type = types.nullOr types.str;
          default = null;
          description = ''
            Expected SHA-256 of a downloaded file, as hex, SRI or Nix base32.
            Required for downloads unless allowUnverified is set.
          '';
        };
        allowUnverified = mkOption {
          type = types.bool;
          default = false;
          description = ''
            Download without a hash. The file is fetched once, keyed by its URL,
            and never checked or refreshed. For URLs whose content legitimately
            changes, where pinning a hash would only break.
          '';
        };
        fileName = mkOption {
          type = types.str;
          default = baseNameOf (if config.url != null then config.url else config.path);
          defaultText = literalExpression "baseNameOf (url or path)";
          description = "Name of the stored file. Links are named independently.";
        };
        seedFrom = mkOption {
          type = types.listOf types.str;
          default = [ ];
          example = [ "/nix/store/<hash>-model.safetensors" ];
          description = ''
            Existing copies to use before downloading, tried in order: the
            first that exists and matches sha256 is copied into place (with a
            reflink where the filesystem allows). Paths that do not exist are
            skipped. Requires sha256.
          '';
        };
        links = mkOption {
          type = types.listOf types.str;
          default = [ ];
          example = [ "/srv/models/linked/vae/ae.safetensors" ];
          description = "Absolute paths of symlinks to create pointing at the file.";
        };
        target = mkOption {
          type = types.str;
          readOnly = true;
          description = "Where the file lives once fetched (the links' target).";
        };
      };
      config.target =
        if config.path != null then
          config.path
        else
          let
            key =
              if config.sha256 != null then
                normalizeSha256 config.sha256
              else
                "url-" + builtins.hashString "sha256" (toString config.url);
          in
          "${cfg.stateDir}/blobs/${key}/${config.fileName}";
    };

  entries = lib.mapAttrsToList (name: f: {
    inherit name;
    inherit (f)
      url
      path
      fileName
      links
      target
      seedFrom
      ;
    sha256 = if f.sha256 != null then normalizeSha256 f.sha256 else null;
  }) cfg.files;

  manifest = pkgs.writeText "file-fetcher-manifest.json" (
    builtins.toJSON {
      files = entries;
      inherit (cfg) auth;
    }
  );

  fetcher = pkgs.writeShellApplication {
    name = "file-fetcher";
    runtimeInputs = with pkgs; [
      coreutils
      curl
      findutils
      jq
    ];
    text = builtins.readFile ./file-fetcher.sh;
  };
in
{
  options.services.file-fetcher = {
    enable = mkEnableOption "declaratively fetched files kept outside the Nix store";

    stateDir = mkOption {
      type = types.str;
      default = "/var/lib/file-fetcher";
      description = ''
        Where downloaded files are stored, under blobs/. Everything in blobs/
        that no longer matches a declared download is moved to trash/.
      '';
    };

    trashRetentionDays = mkOption {
      type = types.nullOr types.ints.positive;
      default = 30;
      description = ''
        Days a download stays in <stateDir>/trash/ after it stops being
        declared, before it is deleted. Declaring it again within that time
        restores it without downloading. null keeps the trash forever (empty
        it by hand).
      '';
    };

    files = mkOption {
      type = types.attrsOf (types.submodule fileModule);
      default = { };
      description = "Files to fetch or link, by an arbitrary unique name.";
    };

    auth = mkOption {
      type = types.listOf (
        types.submodule {
          options = {
            urlPattern = mkOption {
              type = types.str;
              example = "^https://huggingface\\.co/";
              description = "Extended regular expression matched against each download URL.";
            };
            tokenVariable = mkOption {
              type = types.str;
              example = "HF_TOKEN";
              description = ''
                Variable from environmentFile holding a token, sent as
                "Authorization: Bearer <token>" to matching URLs. curl does not
                forward it across a redirect to another host.
              '';
            };
          };
        }
      );
      default = [ ];
      description = "Bearer tokens for downloads; the first matching pattern applies.";
    };

    environmentFile = mkOption {
      type = types.nullOr types.path;
      default = null;
      description = "systemd EnvironmentFile providing the variables named in auth.";
    };
  };

  config = mkIf cfg.enable {
    assertions = lib.flatten (
      lib.mapAttrsToList (name: f: [
        {
          assertion = (f.url == null) != (f.path == null);
          message = "services.file-fetcher.files.${name}: set exactly one of url and path.";
        }
        {
          assertion = f.url == null || f.sha256 != null || f.allowUnverified;
          message = "services.file-fetcher.files.${name}: a download needs sha256 (or allowUnverified = true).";
        }
        {
          assertion = f.seedFrom == [ ] || (f.url != null && f.sha256 != null);
          message = "services.file-fetcher.files.${name}: seedFrom needs a download with a sha256 to check the copy against.";
        }
        {
          assertion = f.path == null || lib.hasPrefix "/" f.path;
          message = "services.file-fetcher.files.${name}: path must be absolute.";
        }
        {
          # Hand-placed files are never moved or deleted, which holds only
          # while they stay out of the directory the service cleans up.
          assertion = f.path == null || !(lib.hasPrefix "${cfg.stateDir}/" f.path);
          message = "services.file-fetcher.files.${name}: a hand-placed file must not live inside stateDir (${cfg.stateDir}), where unreferenced files are trashed and deleted.";
        }
        {
          assertion = builtins.all (l: lib.hasPrefix "/" l) f.links;
          message = "services.file-fetcher.files.${name}: links must be absolute paths.";
        }
        {
          assertion =
            !(lib.hasInfix "/" f.fileName) && f.fileName != "" && f.fileName != ".." && f.fileName != ".";
          message = "services.file-fetcher.files.${name}: fileName must be a plain file name.";
        }
      ]) cfg.files
    );

    systemd.services.file-fetcher = {
      description = "Fetch and link declared files";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      # Without the disk, fail rather than download onto whatever is underneath.
      unitConfig.RequiresMountsFor = [ cfg.stateDir ];
      # Not oneshot: a switch starts or restarts this and moves on instead of
      # waiting for downloads. RemainAfterExit keeps it "active" once done, so
      # a changed manifest restarts it on the next switch. Restart it by hand
      # to re-run.
      serviceConfig = {
        Type = "exec";
        RemainAfterExit = true;
        ExecStart = "${lib.getExe fetcher} ${manifest}";
        Environment = [
          "STATE_DIR=${cfg.stateDir}"
        ]
        ++ lib.optional (
          cfg.trashRetentionDays != null
        ) "TRASH_RETENTION_DAYS=${toString cfg.trashRetentionDays}";
        EnvironmentFile = lib.optional (cfg.environmentFile != null) cfg.environmentFile;
        RuntimeDirectory = "file-fetcher";
        RuntimeDirectoryMode = "0700";
        # Failed downloads (network, a hash mismatch) retry; finished files
        # are skipped, and interrupted downloads resume.
        Restart = "on-failure";
        RestartSec = "10min";
        Nice = 10;
        IOSchedulingClass = "idle";
        # Bounds the dirty page cache this service can build up (the kernel
        # limits dirty data per cgroup to a share of its memory). Unbounded,
        # hours of multi-GB writes keep a slow disk's writeback queue full, and
        # anything that syncs that filesystem stalls behind it: on a USB disk,
        # unmounting a container's overlay held up Docker for over ten minutes.
        MemoryHigh = lib.mkDefault "1G";
        # Root, to place links wherever they are declared, but kept off the OS.
        ProtectSystem = "full";
        ProtectHome = "read-only";
        PrivateTmp = true;
        NoNewPrivileges = true;
        UMask = "0022";
      };
    };
  };
}
