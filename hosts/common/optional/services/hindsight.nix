{
  config,
  lib,
  pkgs,
  ...
}:
let
  hostName = config.networking.hostName;
  models = pkgs.my-sd-models.machinePrimaryLLMs.${hostName};
  planningRecipe =
    if lib.hasPrefix "user." models.planning || lib.hasPrefix "builtin." models.planning then
      models.planning
    else
      "builtin.${models.planning}";
  lemonadeUrl = "http://127.0.0.1:${toString config.hardware.amd-npu.lemonade.port}";
  rerankerModel = "bge-reranker-v2-m3-GGUF";
in
{
  config = lib.mkMerge [
    { services.hindsight.enable = lib.mkDefault true; }
    (lib.mkIf config.services.hindsight.enable {
      services.hindsight = {
        # Inference runs in Lemonade; keep the API's Python closure CPU-only.
        package =
          lib.mkDefault
            (import pkgs.path { system = pkgs.stdenv.hostPlatform.system; }).hindsight-api-slim;
        environmentFile = config.sops.templates."hindsight.env".path;
        extraEnvironment = {
          HINDSIGHT_API_LLM_PROVIDER = "openai";
          HINDSIGHT_API_LLM_BASE_URL = "${lemonadeUrl}/api/v1";
          HINDSIGHT_API_LLM_MODEL = models.planning;
          HINDSIGHT_API_EMBEDDINGS_PROVIDER = "openai";
          HINDSIGHT_API_EMBEDDINGS_OPENAI_BASE_URL = "${lemonadeUrl}/api/v1";
          HINDSIGHT_API_EMBEDDINGS_OPENAI_MODEL = models.embedding;
          # Lemonade's rerank endpoint uses the Cohere-compatible request format.
          HINDSIGHT_API_RERANKER_PROVIDER = "cohere";
          HINDSIGHT_API_RERANKER_COHERE_BASE_URL = "${lemonadeUrl}/v1/rerank";
          HINDSIGHT_API_RERANKER_COHERE_MODEL = rerankerModel;
        };
      };

      hardware.amd-npu.lemonade.models = [ rerankerModel ];
      # Consolidation prompts exceed Lemonade's 4096-token default.
      hardware.amd-npu.lemonade.recipeOptions.${planningRecipe}.ctx_size = lib.mkDefault 32768;

      sops.secrets."homelab/lemonade/api-key" = { };
      sops.templates."hindsight.env" = {
        content = ''
          HINDSIGHT_API_LLM_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
          HINDSIGHT_API_EMBEDDINGS_OPENAI_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
          HINDSIGHT_API_RERANKER_COHERE_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
        '';
        restartUnits = [ "hindsight.service" ];
      };

      systemd.services.hindsight = {
        wants = [ "lemond.service" ];
        after = [ "lemond.service" ];
      };
    })
  ];
}
