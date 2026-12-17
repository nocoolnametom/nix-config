{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:
let
  cfg = config.programs.build-cbz-summary;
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
  };

  config = {
    sops.secrets.${keySecret}.owner = configVars.username;
    environment.systemPackages = [ pkgs.build-cbz-summary ];
    environment.etc."build-cbz-summary/config.toml".source =
      (pkgs.formats.toml { }).generate "build-cbz-summary.toml"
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
          };
        };
  };
}
