{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:
let
  cfg = config.programs.manga-photo;
  smeagolLan = "smeagol.${configVars.homeLanDomain}";
  keySecret = "homelab/lemonade/api-key";

  # Every my-sd-models file under its attribute path ("zit.cyberrealistic",
  # "loras.zit.realism.v67-photorealistic"), so configs name models the way
  # my-sd-models does and the file name lives in one place. `manga-photo
  # --list-models TEXT` searches it.
  catalog =
    let
      walk =
        prefix: set:
        lib.concatLists (
          lib.mapAttrsToList (
            k: v:
            let
              path = if prefix == "" then k else "${prefix}.${k}";
            in
            if lib.isAttrs v && v ? name && v ? installPaths then
              [
                {
                  name = path;
                  value = {
                    file = v.name;
                    paths = v.installPaths;
                  };
                }
              ]
            else if lib.isAttrs v then
              walk path v
            else
              [ ]
          ) set
        );
    in
    pkgs.writeText "manga-photo-models.json" (
      builtins.toJSON (lib.listToAttrs (walk "" pkgs.my-sd-models.lib.models))
    );
in
{
  # manga-photo (pkgs/manga-photo): rebuilds manga pages as photorealistic
  # comics on ComfyUI. These options become /etc/manga-photo/config.toml, the
  # defaults for every account; ~/.config/manga-photo/config.toml and
  # `--config run.toml` override them key by key, and command-line flags
  # override everything. Model settings take my-sd-models names (see the
  # catalog above) or plain ComfyUI file names.
  options.programs.manga-photo = {
    comfyuiUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://${smeagolLan}:${toString configVars.networking.ports.tcp.comfyui}";
      description = "ComfyUI server that renders the panels.";
    };
    llmHost = lib.mkOption {
      type = lib.types.str;
      default = "bill";
      description = ''
        Lemonade host that describes the panels: its address comes from
        configVars.networking.subnets, and its model from its `comicReader`
        role in my-sd-models' machinePrimaryLLMs (the model
        build-cbz-summary reads pages with).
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
          or (throw "manga-photo: ${cfg.llmHost} has no 'comicReader' model in my-sd-models' machinePrimaryLLMs; set programs.manga-photo.llmModel");
      defaultText = lib.literalExpression "pkgs.my-sd-models.machinePrimaryLLMs.<llmHost>.comicReader";
      description = ''
        Vision model that describes each panel and answers the content guard,
        as `llmUrl`'s /models lists it.
      '';
    };
    model = lib.mkOption {
      type = lib.types.str;
      default = "zit.cyberrealistic";
      description = "Default Z-Image diffusion model: a my-sd-models name or a ComfyUI file name.";
    };
    loras = lib.mkOption {
      type = lib.types.listOf (lib.types.attrsOf lib.types.anything);
      default = [ ];
      example = [
        {
          model = "loras.zit.realism.v67-photorealistic";
          weight = 0.3;
        }
      ];
      description = ''
        LoRAs every run uses unless a later config sets its own list: each
        `{ model; weight; trigger?; when? }`, as `[[loras]]` in the config
        file (see pkgs/manga-photo/manga_photo.py).
      '';
    };
  };

  config = {
    sops.secrets.${keySecret}.owner = configVars.username;
    environment.systemPackages = [ pkgs.manga-photo ];
    environment.etc."manga-photo/config.toml".source =
      (pkgs.formats.toml { }).generate "manga-photo.toml"
        (
          {
            servers = {
              comfyui = cfg.comfyuiUrl;
              llm = cfg.llmUrl;
              llm_model = cfg.llmModel;
              api_key_file = config.sops.secrets.${keySecret}.path;
            };
            models = {
              catalog = "${catalog}";
              text_encoder = "defaults.z-image-turbo.qwen.text-encoder";
              vae = "defaults.z-image-turbo.vae";
              controlnet = "defaults.z-image-turbo.controlnet.union";
            };
            render.model = cfg.model;
          }
          // lib.optionalAttrs (cfg.loras != [ ]) { inherit (cfg) loras; }
        );
  };
}
