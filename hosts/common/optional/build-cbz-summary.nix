{
  config,
  lib,
  pkgs,
  configVars,
  inputs,
  ...
}:
let
  cfg = config.programs.build-cbz-summary;
  # The tag vocabulary is private data, kept with the other private inputs.
  secretsVocabulary = "${inputs.nix-secrets}/assets/manga-tag-vocabulary.json";
  # Prompt wording specific to the library (sound effects, tagging rules, the
  # content check's question) is private data too.
  secretsPrompts = "${inputs.nix-secrets}/assets/manga-prompts.json";
  keySecret = "homelab/lemonade/api-key";
  # Magiv3's pinned snapshot, as my-sd-models (nix/manga-models.nix) has hosts
  # download it into Lemonade's Hugging Face cache.
  magiv3 = pkgs.my-sd-models.mangaModels.magiv3;
  lemonadeCache = lib.attrByPath [
    "hardware"
    "amd-npu"
    "lemonade"
    "cacheDir"
  ] "/var/lib/ai-models/lemonade" config;
in
{
  # build-cbz-summary (pkgs/build-cbz-summary): CBZ comics into searchable
  # screenplays with a plot summary. These options become
  # /etc/build-cbz-summary/config.toml, the defaults for every account;
  # ~/.config/build-cbz-summary/config.toml and `--config FILE` override them
  # key by key, and command-line flags override everything.
  options.programs.build-cbz-summary = {
    llmHost = lib.mkOption {
      type = lib.types.str;
      default = "bill";
      description = ''
        Lemonade host that reads the pages: its address comes from
        configVars.networking.subnets, and its model from its `comicReader`
        role in my-sd-models' machinePrimaryLLMs.
      '';
    };
    llmUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://${
        configVars.networking.subnets.${cfg.llmHost}.ip
      }:${toString configVars.networking.ports.tcp.lemonade}/api/v1";
      defaultText = lib.literalExpression ''"http://<llmHost>:<lemonade port>/api/v1"'';
      description = "OpenAI-style API for the vision model.";
    };
    llmModel = lib.mkOption {
      type = lib.types.str;
      default =
        pkgs.my-sd-models.machinePrimaryLLMs.${cfg.llmHost}.comicReader
          or (throw "build-cbz-summary: ${cfg.llmHost} has no 'comicReader' model in my-sd-models' machinePrimaryLLMs; set programs.build-cbz-summary.llmModel");
      defaultText = lib.literalExpression "pkgs.my-sd-models.machinePrimaryLLMs.<llmHost>.comicReader";
      description = "Vision model, as `llmUrl`'s /models lists it.";
    };
    checkModel = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = pkgs.my-sd-models.machinePrimaryLLMs.${cfg.llmHost}.critic or null;
      defaultText = lib.literalExpression "pkgs.my-sd-models.machinePrimaryLLMs.<llmHost>.critic or null";
      description = ''
        Model for the content check ([check] model), on `llmUrl`. A model that
        judges strictly, kept apart from the vision model, which may be tuned
        to describe everything. null: the vision model checks its own summaries.
      '';
    };
    hfHubCache = lib.mkOption {
      type = lib.types.str;
      default = "${lemonadeCache}/hf/hub";
      defaultText = lib.literalExpression ''"''${hardware.amd-npu.lemonade.cacheDir}/hf/hub"'';
      description = ''
        Hugging Face cache holding Magiv3's snapshot (add my-sd-models'
        mangaModels.snapshots to the host's Lemonade `snapshots`). The model
        is loaded from here offline.
      '';
    };
    magiThreads = lib.mkOption {
      type = lib.types.ints.positive;
      default = 16;
      description = "CPU threads for the Magiv3 detector.";
    };
    tagVocabulary = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = if builtins.pathExists secretsVocabulary then secretsVocabulary else null;
      defaultText = lib.literalExpression ''"''${inputs.nix-secrets}/assets/manga-tag-vocabulary.json" if it exists, else null'';
      description = ''
        Tag vocabulary (JSON; format at the top of pkgs/build-cbz-summary/tags.py)
        for --suggest-tags and --write-tags. null: pass --vocabulary.
      '';
    };
    prompts = lib.mkOption {
      type = lib.types.submodule {
        options = {
          sound_effects = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = "Example sound-effect words for the detector rules ([magi] sound_effects).";
          };
          tag_prompt_rules = lib.mkOption {
            type = lib.types.listOf lib.types.str;
            default = [ ];
            description = "Extra rule lines for the tagging prompt ([tags] prompt_rules).";
          };
          content_check_prompt = lib.mkOption {
            type = lib.types.nullOr lib.types.str;
            default = null;
            description = "The content check's question ([check] prompt); --content-check refuses to run without it.";
          };
        };
      };
      # Only the keys declared above: the file may keep notes beside them (a
      # "_comment", an earlier prompt kept for reference), and an unknown key
      # would stop every host that imports this from evaluating (bill and
      # barliman on 2026-12-20).
      default =
        if builtins.pathExists secretsPrompts then
          builtins.intersectAttrs {
            sound_effects = null;
            tag_prompt_rules = null;
            content_check_prompt = null;
          } (lib.importJSON secretsPrompts)
        else
          { };
      defaultText = lib.literalExpression ''lib.importJSON "''${inputs.nix-secrets}/assets/manga-prompts.json" if it exists, else { }'';
      description = "Prompt wording specific to the library, kept with the private inputs.";
    };
  };

  config = {
    sops.secrets.${keySecret}.owner = configVars.username;
    environment.systemPackages = [ pkgs.build-cbz-summary ];
    environment.etc."build-cbz-summary/config.toml".source =
      (pkgs.formats.toml { }).generate "build-cbz-summary.toml"
        (
          {
            llm = {
              url = cfg.llmUrl;
              model = cfg.llmModel;
              api_key_file = config.sops.secrets.${keySecret}.path;
            };
            magi = {
              inherit (magiv3) repo revision;
              hf_hub_cache = cfg.hfHubCache;
              threads = cfg.magiThreads;
            }
            // lib.optionalAttrs (cfg.prompts.sound_effects != null) {
              inherit (cfg.prompts) sound_effects;
            };
            tags =
              lib.optionalAttrs (cfg.tagVocabulary != null) { vocabulary = cfg.tagVocabulary; }
              // lib.optionalAttrs (cfg.prompts.tag_prompt_rules != [ ]) {
                prompt_rules = cfg.prompts.tag_prompt_rules;
              };
          }
          // {
            check =
              lib.optionalAttrs (cfg.prompts.content_check_prompt != null) {
                prompt = cfg.prompts.content_check_prompt;
              }
              // lib.optionalAttrs (cfg.checkModel != null) { model = cfg.checkModel; };
          }
        );
  };
}
