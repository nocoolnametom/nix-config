{
  config,
  lib,
  pkgs,
  ...
}:
let
  hostName = config.networking.hostName;
  models = pkgs.my-sd-models.machinePrimaryLLMs.${hostName};
  # recipeOptions are keyed by the prefixed name.
  recipeName =
    id: if lib.hasPrefix "user." id || lib.hasPrefix "builtin." id then id else "builtin.${id}";
  planningRecipe = recipeName models.planning;
  lemonadeUrl = "http://127.0.0.1:${toString config.hardware.amd-npu.lemonade.port}";
  rerankerModel = models.reranker;
  rerankerRecipe = recipeName rerankerModel;
  # The context the my-sd-models catalog already declares for the planning
  # model, if it is a custom entry that sets one.
  catalogCtx =
    (pkgs.my-sd-models.machineLemonadeModels.${hostName}.customModels or { })
    .${lib.removePrefix "user." models.planning}.recipe_options.ctx_size or null;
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
          # The planning model is shared with interactive agents, so a fact
          # extraction can queue behind them; at the 120 s default about half
          # of the retains on barliman timed out and were dropped. Keep the
          # reasoning budget minimal too: extraction is a structured task.
          HINDSIGHT_API_LLM_TIMEOUT = "900";
          HINDSIGHT_API_LLM_REASONING_EFFORT = "none";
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
      # Consolidation prompts exceed Lemonade's 4096-token default, so raise a
      # planning model left at it. Not one whose catalog entry sets its own
      # context: recipeOptions outrank the catalog, and on barliman (planning =
      # the pinned Inkling every Hermes profile uses) this cut it to 32K.
      hardware.amd-npu.lemonade.recipeOptions = lib.mkMerge [
        (lib.mkIf (catalogCtx == null) {
          ${planningRecipe}.ctx_size = lib.mkDefault 32768;
        })
        # A reranker reads each memory in one batch, and llama-server's default
        # is 512 tokens: one longer memory failed the whole recall with an HTTP
        # 500, so Hermes answered without any. 8192 is this model's full context.
        # --parallel scores 32 of a lookup's 300 memories at a time: 6 s instead
        # of 19 (2027-01-01), for the same top 10. Don't lower
        # HINDSIGHT_API_RERANKER_MAX_CANDIDATES for speed: at 50, over half of
        # the best five memories were cut before they were scored.
        {
          ${rerankerRecipe}.llamacpp_args = lib.mkDefault "-b 8192 -ub 8192 --parallel 32 --kv-unified";
        }
      ];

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
