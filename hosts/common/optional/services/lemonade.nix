###############################################################################
#
#  Lemonade model server (nix-amd-ai) - the homelab's shared wiring
#
#  The host still imports nix-amd-ai and sets the hardware side itself
#  (hardware.amd-npu: gpuTarget, NPU, backends, Strata, lemonade.settings and
#  recipeOptions). This module adds what every Lemonade host here does the
#  same way:
#
#   * the model list: my-sd-models' machineLemonadeModels/<hostname>.nix
#     (`models`, `customModels`, and `snapshots` for direct Hugging Face
#     downloads consumed outside Lemonade, e.g. by Strata or as LoRA adapters)
#   * Lemonade listening on the LAN, with its model tree under
#     /var/lib/ai-models/lemonade, and the browser origins for this host
#   * the API keys from sops (homelab/lemonade/{api-key,admin-key}), shared by
#     every Lemonade host so a client needs one key for all of them
#   * the snapshot downloader unit
#
###############################################################################
{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:
let
  hostName = config.networking.hostName;
  cacheDir = "/var/lib/ai-models/lemonade";
  hfCacheDir = "${cacheDir}/hf/hub";

  catalog = lib.attrByPath [ hostName ] [ ] (pkgs.my-sd-models.machineLemonadeModels or { });
  models =
    if builtins.isAttrs catalog then
      catalog.models or [ ]
    else if builtins.isList catalog then
      catalog
    else
      [ ];
  # Models not in Lemonade's built-in registry, registered by Hugging Face
  # checkpoint (lemond exposes them as user.<name>). A string in an entry's
  # recipe_options may say `@hfHub@` for this host's Hugging Face cache, so a
  # catalog can point llama-server at a pinned snapshot file (e.g. a LoRA
  # adapter passed with `--lora` in llamacpp_args) without knowing the path.
  expandHfHub =
    v: if builtins.isString v then lib.replaceStrings [ "@hfHub@" ] [ hfCacheDir ] v else v;
  customModels = lib.mapAttrs (
    _: entry:
    entry
    // lib.optionalAttrs (entry ? recipe_options) {
      recipe_options = lib.mapAttrs (_: expandHfHub) entry.recipe_options;
    }
  ) (if builtins.isAttrs catalog then catalog.customModels or { } else { });
  # Pinned snapshots consumed directly by services such as Strata, separate
  # from Lemonade's model IDs.
  snapshots = if builtins.isAttrs catalog then catalog.snapshots or [ ] else [ ];

  strataEnabled = config.hardware.amd-npu.strata.enable or false;

  snapshotDownloadCommand =
    snapshot:
    let
      # Older locked my-sd-models revisions predate these transfer fields.
      transport = snapshot.transport or "xet";
      maxWorkers = snapshot.maxWorkers or 8;
      # Hugging Face Hub uses Xet automatically when hf-xet is installed.
      # For snapshots marked `http`, disable that backend for this CLI process.
      transportEnvironment = lib.optionalString (transport == "http") "HF_HUB_DISABLE_XET=1 ";
    in
    "${transportEnvironment}hf download ${
      lib.escapeShellArgs (
        [
          snapshot.repo
          "--revision"
          snapshot.revision
          "--cache-dir"
          hfCacheDir
          "--max-workers"
          (toString maxWorkers)
        ]
        ++ lib.concatMap (pattern: [
          "--include"
          pattern
        ]) snapshot.include
      )
    }";

  subnet = configVars.networking.subnets.${hostName};
  port = toString configVars.networking.ports.tcp.lemonade;

  # What Nix declares, for lemonade-check to compare the live server against.
  # Recipe options as lemond ends up with them: a customModels entry's own
  # recipe_options, under nix-amd-ai's recipeOptions (unset typed keys pruned).
  declaredRecipeOptions =
    lib.recursiveUpdate
      (lib.mapAttrs' (
        name: entry: lib.nameValuePair "user.${name}" (entry.recipe_options or { })
      ) customModels)
      (
        lib.mapAttrs (_: lib.filterAttrs (_: v: v != null)) config.hardware.amd-npu.lemonade.recipeOptions
      );
  # Models other Nix modules register: nix-amd-ai's Strata model.
  moduleModels = lib.optional strataEnabled config.hardware.amd-npu.strata.modelName;
  declared = pkgs.writeText "lemonade-declared.json" (
    builtins.toJSON {
      models = models ++ moduleModels;
      customModels = builtins.attrNames customModels ++ moduleModels;
      recipeOptions = declaredRecipeOptions;
      snapshots = map (s: {
        dir = "${hfCacheDir}/models--${lib.replaceStrings [ "/" ] [ "--" ] s.repo}/snapshots/${s.revision}";
        inherit (s) repo include;
      }) snapshots;
    }
  );

  # Compares the running Lemonade with this host's declaration. Fails (and so
  # alerts) only when something Nix asked for is missing; changes made in the
  # web UI are reported, with what to put in Nix to keep them. Run by the
  # lemonade-check unit; `journalctl -u lemonade-check` shows the last report.
  lemonadeCheck = pkgs.writeShellApplication {
    name = "lemonade-check";
    runtimeInputs = [
      pkgs.curl
      pkgs.jq
    ];
    text = ''
      declared=${declared}
      config_dir="''${XDG_CONFIG_HOME:-$HOME/.config}/lemonade"
      status=0
      indent() { while IFS= read -r line; do printf '  %s\n' "$line"; done; }

      # Downloaded models, from the API rather than `lemonade list`'s table
      # (the table drops the user. prefix and runs long names into the next
      # column). Compare without the user. prefix, which the API also drops.
      live=$(curl -fsS --max-time 60 -H "Authorization: Bearer ''${LEMONADE_API_KEY:-}" \
        "http://127.0.0.1:${port}/api/v1/models?show_all=true" \
        | jq -r '.data[] | select(.downloaded) | .id | sub("^user\\."; "")' | sort -u)
      want=$(jq -r '.models[] | sub("^user\\."; "")' "$declared" | sort -u)

      missing=$(comm -23 <(echo "$want") <(echo "$live"))
      if [ -n "$missing" ]; then
        status=1
        echo "MISSING: declared models not downloaded (lemond-models pulls them):"
        indent <<<"$missing"
      fi

      while IFS=$'\t' read -r repo dir pattern; do
        # The include pattern is a glob; compgen is not in non-interactive bash.
        found=
        for f in "$dir"/$pattern; do
          if [ -e "$f" ]; then
            found=1
            break
          fi
        done
        if [ -z "$found" ]; then
          status=1
          echo "MISSING: snapshot $repo: $pattern (lemonade-extra-snapshots fetches it)"
        fi
      done < <(jq -r '.snapshots[] | . as $s | .include[] | [$s.repo, $s.dir, .] | @tsv' "$declared")

      extra=$(comm -13 <(echo "$want") <(echo "$live"))
      if [ -n "$extra" ]; then
        echo "UI: downloaded but not in my-sd-models' machineLemonadeModels/${hostName}.nix (add to \`models\`, or delete them):"
        indent <<<"$extra"
      fi

      if [ -f "$config_dir/user_models.json" ]; then
        ui_models=$(jq -r --slurpfile d "$declared" \
          'keys[] | select(. as $k | $d[0].customModels | index($k) | not)' "$config_dir/user_models.json")
        if [ -n "$ui_models" ]; then
          echo "UI: models registered in the web UI, not in \`customModels\` (see $config_dir/user_models.json):"
          indent <<<"$ui_models"
        fi
      fi

      if [ -f "$config_dir/recipe_options.json" ]; then
        # Per model, the options whose value differs from what Nix declares.
        drift=$(jq --slurpfile d "$declared" '
          to_entries
          | map(.key as $k
                | ($d[0].recipeOptions[$k] // {}) as $nix
                | {key: $k, value: (.value | with_entries(select(.value != $nix[.key])))})
          | map(select(.value != {}))
          | from_entries' "$config_dir/recipe_options.json")
        if [ "$drift" != "{}" ]; then
          echo "UI: recipe options set in the web UI that Nix does not declare (keep them with"
          echo "    hardware.amd-npu.lemonade.recipeOptions, or customModels.<name>.recipe_options):"
          indent <<<"$drift"
        fi
      fi

      [ "$status" -eq 0 ] && echo "OK: every declared model and snapshot is present"
      exit "$status"
    '';
  };
in
{
  # Keep all local AI payloads under one root; Lemonade keeps its own tree below it.
  systemd.tmpfiles.rules = [
    "d '/var/lib/ai-models' 0755 root root - -"
    "d '${cacheDir}' 0777 root root - -"
  ];

  hardware.amd-npu.lemonade = {
    user = configVars.username;
    autoStart = true;
    # Listen on LAN interfaces; the API key gates every request.
    host = "0.0.0.0";
    inherit cacheDir;
    # No Tauri desktop app: these hosts are headless; avoids the Rust+npm build.
    desktopApp.enable = false;
    inherit models customModels;
    pruneUnlistedModels = false;
    # Required for browser UI/API access from other machines.
    allowedOrigins = [
      "http://${subnet.ip}:${port}"
      "http://${subnet.name}.${configVars.homeLanDomain}:${port}"
    ];
  };

  networking.firewall.allowedTCPPorts = [ configVars.networking.ports.tcp.lemonade ];

  # Lemonade API key. lemond reads LEMONADE_API_KEY and, once set, requires a
  # matching `Authorization: Bearer <key>` header on every /api/, /v1/, /v0/,
  # /mcp and /metrics route (lemonade request_middleware.cpp); an empty key
  # leaves them open.
  #
  # The value reaches lemond through a rendered sops env file rather than the
  # unit's Environment= block: sops-nix substitutes config.sops.placeholder only
  # inside sops.templates, and systemd reads the file as root before dropping to
  # the service user, so the default 0400 root-owned file is still readable.
  sops.secrets."homelab/lemonade/api-key" = { };
  sops.secrets."homelab/lemonade/admin-key" = { };
  # lemond reads LEMONADE_ADMIN_API_KEY (not LEMONADE_ADMIN_KEY); the wrong name
  # is silently ignored and /internal/* then accepts the regular key.
  sops.templates."lemonade.env" = {
    content = ''
      LEMONADE_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
      LEMONADE_ADMIN_API_KEY=${config.sops.placeholder."homelab/lemonade/admin-key"}
    '';
    # The env file is read at process start, so rotating either key must restart lemond.
    restartUnits = [ "lemond.service" ];
  };
  systemd.services.lemond.serviceConfig.EnvironmentFile = config.sops.templates."lemonade.env".path;

  # The model reconciler uses the Lemonade CLI, which reads its API key from the
  # environment. Give it only the regular key needed for /api/v1 requests.
  sops.templates."lemonade-model-sync.env".content = ''
    LEMONADE_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
  '';
  sops.templates."lemonade-model-sync.env".restartUnits = [ "lemond-models.service" ];
  systemd.services.lemond-models.serviceConfig.EnvironmentFile =
    config.sops.templates."lemonade-model-sync.env".path;

  # Lemonade cannot pull every backend's weights by its catalog model ID. Fetch
  # the pinned snapshots declared in machineLemonadeModels/<host>.nix directly
  # into the same HF cache used by Lemonade. Keep their repo, revision, and
  # include patterns in sync with the service that consumes their files. If a
  # source is gated, add its token through SOPS here rather than putting
  # credentials in the catalog.
  systemd.services.lemonade-extra-snapshots = lib.mkIf (snapshots != [ ]) {
    description = "Download pinned Hugging Face snapshots required by host services";
    # On its own, not only when strata-prepare pulls it in: LoRA adapters and
    # other snapshots are needed on hosts without Strata too.
    wantedBy = [ "multi-user.target" ];
    wants = [ "network-online.target" ];
    after = [ "network-online.target" ];
    path = [ pkgs.python3Packages."huggingface-hub" ];
    environment = {
      # Bound individual Hub HTTP/metadata requests; the outer systemd timeout
      # below also covers a stalled transfer implementation.
      HF_HUB_DOWNLOAD_TIMEOUT = "300";
      HF_HUB_ETAG_TIMEOUT = "60";
      HF_HUB_DISABLE_UPDATE_CHECK = "1";
    };
    unitConfig = {
      # A successful retry should also re-run Strata prep if its first attempt
      # failed because a previous download was incomplete.
      OnSuccess = lib.mkIf strataEnabled [ "strata-prepare.service" ];
      StartLimitIntervalSec = "1d";
      StartLimitBurst = 3;
    };
    serviceConfig = {
      Type = "oneshot";
      User = configVars.username;
      # Large model snapshots can take hours, but must not wait forever. Failed
      # attempts resume from Hugging Face's .incomplete cache files.
      TimeoutStartSec = "4h";
      # Stay "active" after a successful run. strata-prepare Requires this unit,
      # and without this a finished oneshot is re-run every time strata-prepare
      # pulls it in (OnSuccess above), until StartLimitBurst is hit.
      RemainAfterExit = true;
      Restart = "on-failure";
      RestartSec = "5min";
    };
    script = ''
      set -euo pipefail
      ${lib.concatMapStringsSep "\n" snapshotDownloadCommand snapshots}
    '';
  };

  # Require the snapshot fetch to finish before strata-prepare checks its model
  # path and builds the pack/MTP runtime. A failed download should fail Strata
  # preparation visibly instead of racing it or silently using another revision.
  systemd.services.strata-prepare = lib.mkIf (snapshots != [ ] && strataEnabled) {
    requires = [ "lemonade-extra-snapshots.service" ];
    after = [ "lemonade-extra-snapshots.service" ];
  };

  # Daily: fetch whatever is still missing, then report. lemond-models (from
  # nix-amd-ai) and the snapshot unit otherwise only run at boot and switch,
  # and lemond-models logs a failed pull without failing, so a download that
  # broke once would stay missing until the next reboot.
  systemd.services.lemonade-refresh = {
    description = "Retry missing Lemonade models and snapshots, then check them";
    after = [ "lemond.service" ];
    requires = [ "lemond.service" ];
    serviceConfig.Type = "oneshot";
    script =
      lib.optionalString (snapshots != [ ]) ''
        # Active (RemainAfterExit) after a good run, so this is a no-op then;
        # after a failure it gets a fresh attempt.
        systemctl reset-failed lemonade-extra-snapshots.service || true
        systemctl start lemonade-extra-snapshots.service || true
      ''
      + ''
        systemctl start --wait lemond-models.service || true
        systemctl start lemonade-check.service
      '';
  };
  systemd.timers.lemonade-refresh = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 04:30";
      RandomizedDelaySec = "30min";
      Persistent = true;
    };
  };

  systemd.services.lemonade-check = {
    description = "Compare Lemonade's models and settings with the Nix declaration";
    after = [ "lemond.service" ];
    serviceConfig = {
      Type = "oneshot";
      User = configVars.username;
      EnvironmentFile = config.sops.templates."lemonade-model-sync.env".path;
      ExecStart = lib.getExe lemonadeCheck;
    };
  };

  services.systemd-failure-alert.additional-services = [
    "lemond"
    "lemonade-check"
  ]
  ++ lib.optional (snapshots != [ ]) "lemonade-extra-snapshots"
  ++ lib.optional strataEnabled "strata-prepare";
}
