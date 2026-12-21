{
  lib,
  pkgs,
  config,
  configVars,
  ...
}:
let
  ssoProvider = config.services.ssoProvider.openwebui or "authentik";
  useKanidm = ssoProvider == "kanidm-oidc";
  lemonadeCatalogs = pkgs.my-sd-models.machineLemonadeModels or { };
  lemonadeCatalog = lib.attrByPath [ config.networking.hostName ] { } lemonadeCatalogs;
  lemonadeDefaults =
    if builtins.isAttrs lemonadeCatalog then
      lemonadeCatalog.defaults
        or (throw "Open WebUI requires named defaults in machineLemonadeModels/${config.networking.hostName}")
    else
      throw "Open WebUI requires a structured machineLemonadeModels/${config.networking.hostName} catalog";
  ttsDefaults = lemonadeDefaults.tts;
  sttDefaults = lemonadeDefaults.stt;
  taskDefaults = lemonadeDefaults.task;
  realtimeDefaults = lemonadeDefaults.realtime;
  managedConfigKeys = [
    "webui.url"
    "ui.enable_signup"
    "ui.default_user_role"
    "web.search.enable"
    "web.search.engine"
    "web.search.result_count"
    "web.search.concurrent_requests"
    "web.search.trust_env"
    "web.loader.concurrent_requests"
    "openai.enable"
    "openai.api_base_urls"
    "openai.api_keys"
    "openai.api_configs"
    "ollama.enable"
    "task.model.default"
    "task.model.external"
    "subagents.enable"
    "subagents.background_enabled"
    "audio.stt.engine"
    "audio.stt.openai.api_base_url"
    "audio.stt.openai.api_key"
    "audio.tts.engine"
    "audio.tts.model"
    "audio.tts.voice"
    "audio.tts.openai.api_base_url"
    "audio.tts.openai.api_key"
    "audio.realtime.enabled"
    "audio.realtime.auth_type"
    "audio.realtime.model"
    "audio.realtime.transcription_model"
    "audio.realtime.openai.api_base_url"
    "audio.realtime.openai.api_key"
    "audio.realtime.voice"
  ]
  ++ lib.optionals (config.services.obscuraWebLoader.enable or false) [
    "web.loader.engine"
    "web.loader.external_web_loader_url"
    "web.loader.external_web_loader_api_key"
  ];
  managedConfigKeysSql = lib.concatMapStringsSep ", " (key: "'${key}'") managedConfigKeys;
  lemonadeApiBase = "http://127.0.0.1:${toString configVars.networking.ports.tcp.lemonade}/api/v1";
  audioHost = lemonadeDefaults.audioHost or config.networking.hostName;
  lemonadeAudioApiBase =
    if audioHost == config.networking.hostName then
      lemonadeApiBase
    else
      "http://${
        configVars.networking.subnets.${audioHost}.ip
      }:${toString configVars.networking.ports.tcp.lemonade}/api/v1";

  # Declared tools: open-webui-tools/declare-tools.py, run with Open WebUI's
  # own Python modules against its database.
  owuPackage = config.services.open-webui.package;
  # The interpreter the package was built with; the module path comes from
  # its launcher at run time (declare-tools.py, use_open_webui_path).
  owuPython = (builtins.head owuPackage.dependencies).pythonModule;
  # Lemonade servers by model-id prefix: this host's, and the cloud providers
  # it forwards to (a model `bill.X` is X on the provider named bill).
  lemonadeCloudProviders =
    lib.attrByPath
      [
        "hardware"
        "amd-npu"
        "lemonade"
        "settings"
        "cloud_providers"
      ]
      [ ]
      config;
  # Model IDs as this host's Lemonade lists them, the only names
  # lemonadeChatModels can use: this host's my-sd-models catalog and the
  # Strata model nix-amd-ai registers; `<provider>.<id>` for each cloud
  # provider that is another host's Lemonade (its catalog); and `pool.<id>`
  # for what Olla offers (hosts/common/optional/services/olla.nix). Lemonade
  # lists custom models without their `user.` prefix.
  withoutUser = lib.removePrefix "user.";
  catalogIds = host: map withoutUser ((lemonadeCatalogs.${host} or { }).models or [ ]);
  lemonadeIds =
    map withoutUser (config.hardware.amd-npu.lemonade.models or [ ])
    ++ lib.optional (config.hardware.amd-npu.strata.enable or false
    ) config.hardware.amd-npu.strata.modelName
    ++ lib.concatMap (p: map (id: "${p.name}.${id}") (catalogIds p.name)) lemonadeCloudProviders
    ++ lib.optionals (lib.any (p: p.name == "pool") lemonadeCloudProviders) (
      map (id: "pool.${withoutUser id}") config.services.olla.models
    );
  unknownChatModels = lib.filter (
    id: !lib.elem id lemonadeIds
  ) config.services.open-webui.lemonadeChatModels;
  declaredToolsConfig = pkgs.writeText "open-webui-declared-tools.json" (
    builtins.toJSON {
      tools = lib.mapAttrsToList (id: t: {
        inherit id;
        inherit (t)
          name
          description
          forVisionModels
          models
          ;
        source = "${t.source}";
      }) config.services.open-webui.declaredTools;
      chatModels = config.services.open-webui.lemonadeChatModels;
      lemonade = [
        {
          prefix = "";
          base = lemonadeApiBase;
        }
      ]
      ++ map (p: {
        prefix = "${p.name}.";
        base = p.base_url;
      }) lemonadeCloudProviders;
      healthUrl = "http://127.0.0.1:${toString config.services.open-webui.port}/health";
      capabilities = config.services.open-webui.modelCapabilities;
      systemPrompts = config.services.open-webui.modelSystemPrompts;
      functions = lib.mapAttrsToList (id: f: {
        inherit id;
        inherit (f)
          name
          description
          models
          valves
          ;
        source = "${f.source}";
      }) config.services.open-webui.declaredFunctions;
      workspaceModels = lib.mapAttrs (_: m: {
        inherit (m) name params meta;
        base_model_id = m.baseModel;
      }) config.services.open-webui.declaredModels;
      skills = lib.mapAttrsToList (id: s: {
        inherit id;
        inherit (s) name description content;
      }) config.services.open-webui.declaredSkills;
    }
  );
  capabilitiesDeclared = lib.any (v: v != { }) (
    lib.attrValues config.services.open-webui.modelCapabilities
  );
  runDeclaredTools =
    config.services.open-webui.enable
    && (
      config.services.open-webui.declaredTools != { }
      || capabilitiesDeclared
      || config.services.open-webui.modelSystemPrompts != { }
      || config.services.open-webui.declaredFunctions != { }
      || config.services.open-webui.declaredModels != { }
      || config.services.open-webui.declaredSkills != { }
    );
in
{
  imports = [
    {
      options.services.open-webui.lemonadeChatModels = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        description = ''
          Lemonade model IDs exposed through the Open WebUI chat connection.
          An explicit nonempty list prevents newly installed non-chat or restricted
          models from appearing automatically. Model access grants are managed in
          Open WebUI separately.
        '';
      };
      options.services.open-webui.defaultChatModel = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "Inkling-2-Mini-GGUF";
        description = ''
          Model new chats start on (DEFAULT_MODELS), one of lemonadeChatModels.
          A default only: Open WebUI reads it while its database holds no
          default of its own, so a default picked in the admin settings wins.
        '';
      };
      options.services.open-webui.lemonadeAudioApiBase = lib.mkOption {
        type = lib.types.nonEmptyStr;
        default = lemonadeAudioApiBase;
        description = "Lemonade API base URL used for audio models.";
      };
      options.services.open-webui.declaredTools = lib.mkOption {
        description = ''
          Workspace tools installed from Nix (the open-webui-declared-tools
          unit, at every start). Nix's changes land unless the web UI changed
          the same thing: a tool edited in the UI keeps its code, and a tool
          removed from a model in the UI stays removed. Every user may use
          them.
        '';
        default = { };
        type = lib.types.attrsOf (
          lib.types.submodule {
            options = {
              name = lib.mkOption {
                type = lib.types.str;
                description = "Name shown in Open WebUI.";
              };
              description = lib.mkOption {
                type = lib.types.str;
                description = "Description shown in Open WebUI.";
              };
              source = lib.mkOption {
                type = lib.types.path;
                description = "The tool's Python source (an Open WebUI Tools class).";
              };
              forVisionModels = lib.mkOption {
                type = lib.types.bool;
                default = false;
                description = "Attach it to every chat model Lemonade labels `vision`.";
              };
              models = lib.mkOption {
                type = lib.types.listOf lib.types.str;
                default = [ ];
                description = "Other models to attach it to, by Open WebUI model id.";
              };
            };
          }
        );
      };
      options.services.open-webui.declaredFunctions = lib.mkOption {
        description = ''
          Functions (filters and the like) installed from Nix by the
          open-webui-declared-tools unit, switched on when first installed.
          Nix's changes land unless the web UI changed the same thing: a
          function edited in the UI keeps its code, one switched off stays
          off, a valve changed in the UI keeps its value, and a filter removed
          from a model in the UI stays removed.
        '';
        default = { };
        type = lib.types.attrsOf (
          lib.types.submodule {
            options = {
              name = lib.mkOption {
                type = lib.types.str;
                description = "Name shown in Open WebUI.";
              };
              description = lib.mkOption {
                type = lib.types.str;
                description = "Description shown in Open WebUI.";
              };
              source = lib.mkOption {
                type = lib.types.path;
                description = "The function's Python source (an Open WebUI Filter, Pipe or Action class).";
              };
              models = lib.mkOption {
                type = lib.types.listOf lib.types.str;
                default = [ ];
                description = "Models to attach it to as a filter, by Open WebUI model id.";
              };
              valves = lib.mkOption {
                type = lib.types.attrsOf lib.types.anything;
                default = { };
                description = "Valve values to set (the function's Valves settings).";
              };
            };
          }
        );
      };
      options.services.open-webui.declaredModels = lib.mkOption {
        description = ''
          Workspace models (Workspace > Models) kept by the
          open-webui-declared-tools unit, created private to the admin
          account; share them in the web UI. The name, the base model and
          each top-level key of params and meta are Nix's unless the web UI
          changed that one after Nix set it; a model deleted in the UI is not
          recreated. A model made in the UI before Nix declared it keeps any
          value that differs from Nix's.
        '';
        default = { };
        type = lib.types.attrsOf (
          lib.types.submodule {
            options = {
              name = lib.mkOption {
                type = lib.types.str;
                description = "Name shown in Open WebUI.";
              };
              baseModel = lib.mkOption {
                type = lib.types.str;
                description = "The Open WebUI model id it runs on.";
              };
              params = lib.mkOption {
                type = lib.types.attrsOf lib.types.anything;
                default = { };
                description = "Model parameters: `system` (the system prompt), temperature, function_calling and so on.";
              };
              meta = lib.mkOption {
                type = lib.types.attrsOf lib.types.anything;
                default = { };
                description = "Model metadata: description, capabilities, toolIds, filterIds, knowledge and so on.";
              };
            };
          }
        );
      };
      # Model capabilities (Workspace > Models > Capabilities) set by the
      # open-webui-declared-tools unit. Nix's value lands unless the web UI
      # switched that capability after Nix last set it. Models Open WebUI
      # holds no settings for yet are skipped (making them would change
      # who may use them); save one once in the UI to include it.
      options.services.open-webui.modelCapabilities =
        let
          capabilities =
            description:
            lib.mkOption {
              type = lib.types.attrsOf lib.types.bool;
              default = { };
              example = {
                vision = false;
              };
              inherit description;
            };
        in
        {
          allModels = capabilities "Capabilities set on every Lemonade chat model.";
          visionModels = capabilities "Capabilities set on the chat models Lemonade labels `vision`.";
          textModels = capabilities "Capabilities set on the chat models Lemonade doesn't label `vision`.";
          models = lib.mkOption {
            type = lib.types.attrsOf (lib.types.attrsOf lib.types.bool);
            default = { };
            example = {
              "Llama-3.2-3B-Instruct-GGUF".video_generation = false;
            };
            description = "Capabilities by Open WebUI model id, applied after the others.";
          };
        };
      # System prompts (Workspace > Models > System Prompt), set the same way
      # as the capabilities above: a prompt edited in the UI after Nix set it
      # is kept, and models without settings yet are skipped.
      options.services.open-webui.modelSystemPrompts = lib.mkOption {
        type = lib.types.attrsOf lib.types.str;
        default = { };
        description = "System prompt by Open WebUI model id.";
      };
      # Workspace skills: instructions a model loads (view_skill) when a
      # request fits the description, or when the user names it with `$`.
      # Installed the same way as the tools: a skill edited in the UI keeps
      # its text. Every user's models may use them.
      options.services.open-webui.declaredSkills = lib.mkOption {
        default = { };
        description = "Skills by id (lowercase letters, digits, `-` and `_`).";
        type = lib.types.attrsOf (
          lib.types.submodule {
            options = {
              name = lib.mkOption {
                type = lib.types.str;
                description = "Name shown in Open WebUI.";
              };
              description = lib.mkOption {
                type = lib.types.str;
                description = "When to use it; models see this to decide whether to load it.";
              };
              content = lib.mkOption {
                type = lib.types.str;
                description = "The instructions (Markdown).";
              };
            };
          }
        );
      };
    }
  ];

  assertions = [
    {
      assertion = config.services.open-webui.lemonadeChatModels != [ ];
      message = "Open WebUI's Lemonade chat model list must not be empty.";
    }
    {
      assertion =
        config.services.open-webui.defaultChatModel == null
        || lib.elem config.services.open-webui.defaultChatModel config.services.open-webui.lemonadeChatModels;
      message = "services.open-webui.defaultChatModel must be one of lemonadeChatModels.";
    }
    {
      assertion = unknownChatModels == [ ];
      message = ''
        services.open-webui.lemonadeChatModels names models Lemonade on
        ${config.networking.hostName} doesn't serve: ${lib.concatStringsSep ", " unknownChatModels}.
        Known: this host's my-sd-models catalog, its Strata model,
        <provider>.<id> from the provider host's catalog, and pool.<id> for Olla's models.
      '';
    }
  ];
  services.open-webui.enable = lib.mkDefault true;
  # `owu-python`: Python with the deployed Open WebUI and its dependencies, so
  # a tool or function can be import-checked against the running version in
  # one command (`owu-python -c 'import my_tool'`). Its throwaway settings
  # never touch /var/lib/open-webui. A Hermes card once spent 15+ turns
  # assembling this PYTHONPATH from the store by hand (2026-12-19).
  environment.systemPackages = lib.mkIf config.services.open-webui.enable (
    let
      owu = config.services.open-webui.package;
      env = pkgs.python3.withPackages (
        _: owu.dependencies ++ [ (pkgs.python3Packages.toPythonModule owu) ]
      );
    in
    [
      (pkgs.writeShellApplication {
        name = "owu-python";
        runtimeInputs = [ pkgs.coreutils ];
        text = ''
          data=$(mktemp -d)
          trap 'rm -rf "$data"' EXIT
          export DATA_DIR=$data WEBUI_SECRET_KEY=owu-python-import-check \
            ENABLE_PERSISTENT_CONFIG=False
          ${env}/bin/python "$@"
        '';
      })
    ]
  );
  # Open WebUI's PyTorch only does small CPU work here (local embeddings,
  # reranking); chat and audio go to Lemonade. On a host with rocmSupport or
  # cudaSupport, pkgs' torch is the GPU build, which no binary cache carries:
  # ROCm torch needs aotriton (~246K compile steps, hours of building), longer
  # than comin's 30-minute build timeout. So take open-webui from the same
  # nixpkgs without the GPU flags: its CPU torch stack is on cache.nixos.org
  # (open-webui itself is unfree, so Hydra skips it, but it builds quickly).
  services.open-webui.package =
    lib.mkDefault
      (import pkgs.path {
        system = pkgs.stdenv.hostPlatform.system;
        config.allowUnfree = true;
      }).open-webui;
  services.open-webui.host = lib.mkDefault "0.0.0.0";
  services.open-webui.port = lib.mkDefault configVars.networking.ports.tcp.openwebui;
  services.open-webui.openFirewall = lib.mkDefault true;
  # Where Open WebUI sends the browser after login (and builds links from).
  # The nixpkgs module defaults it to http://localhost:<port>.
  services.open-webui.environment = {
    WEBUI_URL = "https://${configVars.networking.subdomains.openwebui}.${configVars.homeDomain}";
    ENABLE_SIGNUP = "false";
    DEFAULT_USER_ROLE = "user";
    ENABLE_WEB_SEARCH = "true";
    WEB_SEARCH_ENGINE = "kagi";
    WEB_SEARCH_RESULT_COUNT = "3";
    WEB_SEARCH_CONCURRENT_REQUESTS = "10";
    WEB_SEARCH_TRUST_ENV = "false";
    WEB_LOADER_CONCURRENT_REQUESTS = "10";
    OPENAI_API_BASE_URLS = lemonadeApiBase;
    LEMONADE_MUSIC_API_BASE_URL = config.services.open-webui.lemonadeAudioApiBase;
    OPENAI_API_CONFIGS = builtins.toJSON {
      "0" = {
        enable = true;
        tags = [ ];
        prefix_id = "";
        model_ids = config.services.open-webui.lemonadeChatModels;
        connection_type = "external";
        auth_type = "bearer";
        forward_cookies = false;
        passthrough_params = [ ];
      };
    };
    ENABLE_OPENAI_API = "true";
    ENABLE_OLLAMA_API = "false";
    # Not in managedConfigKeys: a default the admin settings can override.
    DEFAULT_MODELS = lib.mkIf (
      config.services.open-webui.defaultChatModel != null
    ) config.services.open-webui.defaultChatModel;
    TASK_MODEL = taskDefaults.model;
    TASK_MODEL_EXTERNAL = taskDefaults.externalModel;
    # Video generation, rendered by smeagol's ComfyUI through its
    # comfyui-video-api (hosts/common/optional/services/comfyui-video-api.nix).
    # Not in managedConfigKeys: a default the admin settings can override. The
    # connection itself has no environment variable; add it once under
    # Admin > Settings > Videos (OpenAI type, http://<smeagol>:8190/v1).
    ENABLE_VIDEO_GENERATION = "true";
    # Wan 2.2 14B renders are slow: ~10 min per 5 s on smeagol, ~20 on bill,
    # and a 30 s video is a chain of six such segments, possibly queued
    # behind others. Long batches go through the video_batch tool instead,
    # which doesn't hold the chat open.
    VIDEO_GENERATION_TIMEOUT = "10800";
    ENABLE_SUBAGENTS = "true";
    SUBAGENTS_BACKGROUND_ENABLED = "true";
    AUDIO_STT_ENGINE = "";
    AUDIO_STT_MODEL = sttDefaults.model;
    AUDIO_STT_OPENAI_API_BASE_URL = config.services.open-webui.lemonadeAudioApiBase;
    AUDIO_TTS_ENGINE = "openai";
    AUDIO_TTS_MODEL = ttsDefaults.model;
    AUDIO_TTS_VOICE = ttsDefaults.voice;
    AUDIO_TTS_OPENAI_API_BASE_URL = config.services.open-webui.lemonadeAudioApiBase;
    AUDIO_REALTIME_ENABLED = "false";
    AUDIO_REALTIME_AUTH_TYPE = "api_key";
    AUDIO_REALTIME_PROVIDER = "openai";
    AUDIO_REALTIME_MODEL = realtimeDefaults.model;
    AUDIO_REALTIME_TRANSCRIPTION_MODEL = realtimeDefaults.transcriptionModel;
    AUDIO_REALTIME_VOICE = realtimeDefaults.voice;
    AUDIO_REALTIME_OPENAI_API_BASE_URL = config.services.open-webui.lemonadeAudioApiBase;
  };

  # Authentik OIDC secrets
  sops.secrets."open-webui-slug" = { };
  sops.secrets."open-webui-clientid" = { };
  sops.secrets."open-webui-clientsecret" = { };

  # Kanidm OIDC secrets
  sops.secrets."homelab/kanidm/oidc/openwebui/client-secret" = { };
  sops.secrets."homelab/lemonade/api-key" = { };
  sops.templates."open-webui.conf".content =
    (
      if useKanidm then
        ''
          ENABLE_OAUTH_SIGNUP=true
          OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true
          OAUTH_PROVIDER_NAME=Kanidm
          OPENID_PROVIDER_URL=https://${configVars.networking.subdomains.kanidm}.${configVars.homeDomain}/oauth2/openid/openwebui/.well-known/openid-configuration
          OAUTH_CLIENT_ID=openwebui
          OAUTH_CLIENT_SECRET=${config.sops.placeholder."homelab/kanidm/oidc/openwebui/client-secret"}
          OAUTH_SCOPES=openid email profile
          OPENID_REDIRECT_URI=https://${configVars.networking.subdomains.openwebui}.${configVars.homeDomain}/oauth/oidc/callback
          # Kanidm requires PKCE.
          OAUTH_CODE_CHALLENGE_METHOD=S256
        ''
      else
        ''
          ENABLE_OAUTH_SIGNUP=true
          OAUTH_MERGE_ACCOUNTS_BY_EMAIL=true
          OAUTH_PROVIDER_NAME=Authentik
          OPENID_PROVIDER_URL=https://${configVars.networking.subdomains.authentik}.${configVars.homeDomain}/application/o/${
            config.sops.placeholder."open-webui-slug"
          }/.well-known/openid-configuration
          OAUTH_CLIENT_ID=${config.sops.placeholder."open-webui-clientid"}
          OAUTH_CLIENT_SECRET=${config.sops.placeholder."open-webui-clientsecret"}
          OAUTH_SCOPES=openid email profile
          OPENID_REDIRECT_URI=https://${configVars.networking.subdomains.openwebui}.${configVars.homeDomain}/oauth/oidc/callback
        ''
    )
    + ''
      OPENAI_API_KEYS=${config.sops.placeholder."homelab/lemonade/api-key"}
      AUDIO_STT_OPENAI_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
      AUDIO_TTS_OPENAI_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
      AUDIO_REALTIME_OPENAI_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
    '';
  # Open WebUI reads this file only at start, so a changed secret must restart it.
  sops.templates."open-webui.conf".restartUnits = [ "open-webui.service" ];
  services.open-webui.environmentFile = lib.mkDefault config.sops.templates."open-webui.conf".path;

  # Lets a model look at images in the chat, such as the ones its own
  # generate_image calls make (whose results otherwise reach the model only as
  # a link), so it can check and improve its work before asking the user.
  services.open-webui.declaredTools.view_image = {
    name = "View Image";
    description = "Lets the model see an image from the chat (such as one it just generated) to check its own work.";
    source = ./open-webui-tools/view_image.py;
    forVisionModels = true;
  };

  # generate_image with a time limit, for role-play: it skips the turn's
  # picture when ComfyUI is already busy and stops waiting after 5 min (10 min
  # when the player asked for the picture), so the story never hangs on it.
  # Installed for every user but attached to no model here: the models that
  # use it in place of the built-in image tool list it themselves (their
  # meta.toolIds) where they are defined, in the private model repo.
  # Makes videos from many images at once, in the background: each finished
  # video is added to the chat by itself, so a batch of hours doesn't hold the
  # chat open. Uses the video connection set under Admin > Settings > Videos.
  services.open-webui.declaredTools.video_batch = {
    name = "Video Batch";
    description = "Makes videos from many images at once, adding each to the chat as it finishes.";
    source = ./open-webui-tools/video_batch.py;
    forVisionModels = true;
  };

  services.open-webui.declaredTools.scene_image = {
    name = "Scene Image";
    description = "Draws the current scene, giving up after a short wait or when the image server is busy.";
    source = ./open-webui-tools/scene_image.py;
  };

  # For writing a long story chapter by chapter: keeps an editable story bible
  # (a note) from the chat's brief, gives the writer the bible and the next
  # plot points each turn in place of the older chapters, and records what
  # each chapter changed. Attached to no model here: the models that use it
  # list it themselves (their meta.filterIds), like scene_image above. Hosts
  # pick the model that keeps the bible with valves.keeper_model.
  services.open-webui.declaredFunctions.story_keeper = {
    name = "Story Keeper";
    description = "Keeps a long story consistent with its outline and an editable story bible.";
    source = ./open-webui-tools/story_keeper.py;
  };

  # Open WebUI takes every model to see images unless told otherwise, so a
  # text-only model accepts a pasted image and then fails in Lemonade ("image
  # input is not supported"). Follow Lemonade's `vision` label instead, and
  # offer video generation (Admin > Settings > Videos) to every chat model:
  # the text-only ones can still make text-to-video.
  services.open-webui.modelCapabilities = {
    allModels.video_generation = lib.mkDefault true;
    visionModels.vision = lib.mkDefault true;
    textModels.vision = lib.mkDefault false;
  };

  # Installs services.open-webui.declaredTools into the running Open WebUI.
  # Its own unit rather than an ExecStartPost: it waits for the server to come
  # up, which can outlast the main unit's start timeout. Same dynamic user
  # (DynamicUser units with one User= share the uid while both run), state
  # directory and environment as open-webui, so it opens the same database.
  systemd.services.open-webui-declared-tools = lib.mkIf runDeclaredTools {
    description = "Install the Nix-declared Open WebUI tools and model capabilities";
    # open-webui.service: runs at each start of it. multi-user.target: a
    # switch starts new units only when a target wants them, so without it
    # a deploy would not run this until Open WebUI next restarts.
    wantedBy = [
      "open-webui.service"
      "multi-user.target"
    ];
    after = [ "open-webui.service" ];
    bindsTo = [ "open-webui.service" ];
    inherit (config.systemd.services.open-webui) environment;
    serviceConfig = {
      Type = "oneshot";
      # Active after a good run, so a switch that changes the tools (or
      # this unit) runs it again.
      RemainAfterExit = true;
      DynamicUser = true;
      User = "open-webui";
      StateDirectory = "open-webui";
      WorkingDirectory = config.services.open-webui.stateDir;
      inherit (config.systemd.services.open-webui.serviceConfig) EnvironmentFile;
      # What bin/open-webui's wrappers set up, which importing its modules
      # needs: the module path (read from the inner wrapper), and the outer
      # wrapper's variables.
      Environment = [
        "OPEN_WEBUI_WRAPPED=${owuPackage}/bin/.open-webui-wrapped"
        "FRONTEND_BUILD_DIR=${owuPackage.frontend}/share/open-webui"
        "PYTHONNOUSERSITE=true"
      ];
      ExecStart = "${owuPython.interpreter} ${./open-webui-tools/declare-tools.py} ${declaredToolsConfig}";
      TimeoutStartSec = "15min";
    };
  };

  services.systemd-failure-alert.additional-services = lib.mkIf (
    config.services.systemd-failure-alert.enable && runDeclaredTools
  ) [ "open-webui-declared-tools" ];

  # The upstream preStart migration exits early once data/ exists. Run this as
  # a separate command so that its exit cannot skip configuration reconciliation.
  systemd.services.open-webui.serviceConfig.ExecStartPre = lib.mkAfter [
    (pkgs.writeShellScript "open-webui-reconcile-config" ''
      database="${config.services.open-webui.stateDir}/data/webui.db"
      if [ -f "$database" ]; then
        ${pkgs.sqlite}/bin/sqlite3 "$database" <<'SQL'
      DELETE FROM config WHERE key IN (${managedConfigKeysSql});
      ${lib.optionalString (config.services.open-webui.defaultChatModel != null) ''
        -- Open WebUI seeds only keys missing from the database, and a stored
        -- null (no default chosen) would keep DEFAULT_MODELS from applying.
        -- A default picked in the admin settings is a value and is kept.
        DELETE FROM config WHERE key = 'ui.default_models' AND (value IS NULL OR value IN ('null', '""'));
      ''}
      SQL
      fi
    '')
  ];
}
