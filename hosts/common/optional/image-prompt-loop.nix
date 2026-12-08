{
  config,
  lib,
  pkgs,
  configVars,
  ...
}:
let
  cfg = config.programs.image-prompt-loop;
  smeagolLan = "smeagol.${configVars.homeLanDomain}";
  group = "image-prompt-loop";
  keySecret = "homelab/lemonade/api-key";
in
{
  # image-prompt-loop (pkgs/image-prompt-loop): renders on ComfyUI/InvokeAI,
  # critiques with a vision model, rewrites the prompt and repeats; `refine
  # --restyle` keeps a reference image's content in another style. These
  # options become /etc/image-prompt-loop/config.toml, the defaults for every
  # account (Tom's ~/.config/image-prompt-loop/config.toml overrides them key
  # by key); every one can be overridden per run with a command-line flag.
  options.programs.image-prompt-loop = {
    ollamaUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://localhost:${toString configVars.networking.ports.tcp.lemonade}";
      description = "Lemonade-compatible server running the caption and critic models.";
    };
    comfyuiUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://${smeagolLan}:${toString configVars.networking.ports.tcp.comfyui}";
      description = "ComfyUI server used by `refine --backend comfyui`.";
    };
    invokeaiUrl = lib.mkOption {
      type = lib.types.str;
      default = "http://${smeagolLan}:${toString configVars.networking.ports.tcp.invokeai}";
      description = "InvokeAI server used by `refine --backend invokeai`.";
    };
    # No defaults: the host names these from its my-sd-models primary roles
    # (caption/critic in machinePrimaryLLMs/<host>.nix), so the names live in one place.
    captionModel = lib.mkOption {
      type = lib.types.str;
      description = "Lemonade model that writes the first prompt from a reference image.";
    };
    criticModel = lib.mkOption {
      type = lib.types.str;
      description = "Lemonade vision model that reviews each image and rewrites the prompt.";
    };
    template = lib.mkOption {
      type = lib.types.path;
      default = ../../../pkgs/image-prompt-loop/examples/comfyui-zimage-turbo-api.json;
      description = ''
        Default ComfyUI workflow (API format). The default is a Z-Image Turbo
        graph with `%MODEL%`, `%WIDTH%` and `%HEIGHT%` slots, so `--model`
        picks the diffusion model and `--size` the image size.
      '';
    };
    model = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "CyberRealistic_zit_v7.0_fp8.safetensors";
      description = "Default `--model` (fills the workflow's `%MODEL%`); null leaves it to each run.";
    };
    users = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      example = [ "hermes" ];
      description = ''
        Accounts besides the owner's that run the tool: they join the
        `${group}` group, which can read the Lemonade key and use `jobsDir`.
        A running service picks up the group on its next restart.
      '';
    };
    jobsDir = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "/var/lib/hermes/image-jobs";
      description = ''
        A folder the owner and `users` share for batches: images go in, runs
        come out. Group `${group}`, group-writable for files either side
        creates. Null makes none.
      '';
    };
    jobsDirOwner = lib.mkOption {
      type = lib.types.str;
      default = "root";
      example = "hermes";
      description = ''
        Owner of `jobsDir`. Inside a directory another account owns (e.g. a
        service's state directory), it must be that account: systemd-tmpfiles
        refuses to set the folder's ACL across an ownership change.
      '';
    };
  };

  config = {
    sops.secrets.${keySecret} = {
      owner = configVars.username;
      inherit group;
      mode = "0440";
    };
    users.groups.${group}.members = [ configVars.username ] ++ cfg.users;
    environment.systemPackages = [ pkgs.image-prompt-loop ];
    environment.etc."image-prompt-loop/config.toml".source =
      (pkgs.formats.toml { }).generate "image-prompt-loop.toml"
        {
          defaults = {
            ollama_url = cfg.ollamaUrl;
            api_key_file = config.sops.secrets.${keySecret}.path;
            caption_model = cfg.captionModel;
            critic_model = cfg.criticModel;
            backend = "comfyui";
            comfyui_url = cfg.comfyuiUrl;
            invokeai_url = cfg.invokeaiUrl;
            template = "${cfg.template}";
          }
          // lib.optionalAttrs (cfg.model != null) { inherit (cfg) model; };
        };
    systemd.tmpfiles.rules = lib.optionals (cfg.jobsDir != null) [
      "d ${cfg.jobsDir} 2770 ${cfg.jobsDirOwner} ${group} - -"
      # Default ACL: whatever umask the writer has, the other side can edit it.
      "A+ ${cfg.jobsDir} - - - - default:group:${group}:rwX,group:${group}:rwX"
    ];
  };
}
