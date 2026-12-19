# OpenAI-style video API (pkgs/comfyui-video-api) in front of this host's
# ComfyUI, so Open WebUI's video generation (Admin > Settings > Videos, and the
# models' built-in generate_video tool) can render videos here the way its
# image generation already uses ComfyUI. Each model is a ComfyUI workflow; the
# default is Wan 2.2 TI2V-5B (GGUF), text-to-video or image-to-video, whose
# files come from my-sd-models' machineFiles for this host.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.comfyui-video-api;
  workflows = pkgs.comfyui-video-api.workflows;

  modelType = lib.types.submodule {
    options = {
      workflow = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        description = ''
          ComfyUI workflow (API format) for text-to-video, with %PROMPT%,
          %SEED%, %WIDTH%, %HEIGHT%, %FRAMES%, %FPS% and %PREFIX% as whole
          string values where those go. Null: the model needs a start image.
        '';
      };
      imageWorkflow = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = null;
        description = "Workflow used when a start image is given (adds %IMAGE%, a ComfyUI input file name). Null: no image-to-video.";
      };
      imageModel = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "wan2.2-i2v-a14b";
        description = ''
          Another model, by id, that takes this model's requests that come with
          a start image (with its own workflow, fps and limits), so a client's
          default model can send image-to-video to a stronger model.
        '';
      };
      promptSuffix = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "The camera stays still.";
        description = ''
          Text appended to every prompt this model renders, after any
          promptLoras trigger is added: for instructions that hold whatever
          the request asks for.
        '';
      };
      loraNodes = lib.mkOption {
        type = lib.types.attrsOf lib.types.str;
        default = { };
        example = {
          high = "104";
          low = "103";
        };
        description = ''
          Where promptLoras go, by slot name: the workflow node whose `model`
          input each slot's LoRA is put in front of.
        '';
      };
      promptLoras = lib.mkOption {
        type = lib.types.listOf (
          lib.types.submodule {
            options = {
              match = lib.mkOption {
                type = lib.types.nonEmptyListOf lib.types.str;
                description = "Regexes (Python, case-insensitive); the rule applies when any is in the prompt.";
              };
              trigger = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = "The LoRA's trigger word, put at the start of the prompt when it isn't already in it.";
              };
              loras = lib.mkOption {
                type = lib.types.attrsOf lib.types.str;
                description = "LoRA file by slot name (see loraNodes).";
              };
              strength = lib.mkOption {
                type = lib.types.float;
                default = 1.0;
              };
            };
          }
        );
        default = [ ];
        description = ''
          LoRAs added by what the prompt asks for. Only the first rule that
          matches applies, so list the more specific ones first.
        '';
      };
      substitutions = lib.mkOption {
        type = lib.types.attrsOf (
          lib.types.oneOf [
            lib.types.str
            lib.types.int
            lib.types.float
          ]
        );
        default = { };
        example = {
          "%HIGH_MODEL%" = "high-noise.gguf";
          "%STEPS%" = 4;
        };
        description = "Further placeholders the workflows use (model files, sampler settings), by placeholder.";
      };
      fps = lib.mkOption {
        type = lib.types.ints.positive;
        default = 24;
      };
      defaultSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 5;
      };
      maxSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 5;
        description = "Longest video rendered in one piece.";
      };
      maxChainedSeconds = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        example = 30;
        description = ''
          Longest video made as a chain of segments, each starting from the
          last frame of the one before (needs an imageWorkflow). Longer
          requests are refused, with a message naming the limit. Null: no
          chains, so maxSeconds is the limit.
        '';
      };
      segmentSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 5;
        description = "About how long each segment of a chain is (at most maxSeconds).";
      };
      defaultSize = lib.mkOption {
        type = lib.types.str;
        default = "832x480";
        description = "WIDTHxHEIGHT used when a request names no size and has no start image (whose shape is used then).";
      };
      maxPixels = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        example = 832 * 656;
        description = "Largest width times height; larger requests are scaled down to it, keeping their shape. Null: no limit beyond maxSide.";
      };
      maxSide = lib.mkOption {
        type = lib.types.ints.positive;
        default = 1280;
        description = "Largest width or height; larger requests are scaled down to it.";
      };
      sizeMultiple = lib.mkOption {
        type = lib.types.ints.positive;
        default = 32;
        description = "Width and height are rounded to a multiple of this.";
      };
      frameMultiple = lib.mkOption {
        type = lib.types.ints.positive;
        default = 4;
        description = "Frame counts are frameMultiple * k + 1.";
      };
    };
  };

  configFile = pkgs.writeText "comfyui-video-api.json" (
    builtins.toJSON {
      inherit (cfg)
        listen
        port
        comfyuiUrls
        overflowUrls
        overflowAfterMinutes
        outputPrefix
        keepHours
        ;
      models = lib.mapAttrs (
        _: m:
        {
          inherit (m)
            fps
            defaultSeconds
            maxSeconds
            maxChainedSeconds
            segmentSeconds
            defaultSize
            maxSide
            maxPixels
            sizeMultiple
            frameMultiple
            substitutions
            loraNodes
            promptLoras
            promptSuffix
            ;
        }
        // lib.optionalAttrs (m.workflow != null) { workflow = "${m.workflow}"; }
        // lib.optionalAttrs (m.imageWorkflow != null) { imageWorkflow = "${m.imageWorkflow}"; }
        // lib.optionalAttrs (m.imageModel != null) { inherit (m) imageModel; }
      ) cfg.models;
    }
  );
in
{
  options.services.comfyui-video-api = {
    enable = lib.mkEnableOption "an OpenAI-style video generation API backed by ComfyUI";

    listen = lib.mkOption {
      type = lib.types.str;
      default = "0.0.0.0";
      description = "Address to listen on (the LAN by default, for Open WebUI on another host).";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8190;
    };

    comfyuiUrls = lib.mkOption {
      type = lib.types.nonEmptyListOf lib.types.str;
      default = [ "http://127.0.0.1:${toString (config.services.comfyui.docker.port or 8188)}" ];
      description = ''
        ComfyUI servers that render the videos, each holding every model's
        files. Jobs wait in the service's own queue; each server that has
        nothing queued or running takes the next ready segment, oldest job
        first, earlier servers first. One that can't be reached is skipped,
        and one that rejects a job's workflow isn't offered that job again.
      '';
    };

    overflowUrls = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = ''
        ComfyUI servers that only help when the queue backs up, say a slower
        machine with its own work: one takes a segment only after it has
        waited overflowAfterMinutes, plus the rest of any chain it started.
        Once it has nothing more to do, it is told to unload its models.
      '';
    };

    overflowAfterMinutes = lib.mkOption {
      type = lib.types.ints.positive;
      default = 30;
      description = "How long a segment waits for the comfyuiUrls servers before an overflow server may take it.";
    };

    outputPrefix = lib.mkOption {
      type = lib.types.str;
      default = "video/api";
      description = "ComfyUI output file prefix (subfolder/name) for rendered videos.";
    };

    keepHours = lib.mkOption {
      type = lib.types.ints.positive;
      default = 72;
      description = "How long finished videos (and failed jobs) are kept for clients to fetch.";
    };

    apiKeyFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        Environment file setting API_KEY; when set, requests must send it as a
        Bearer token. Null leaves the API open to whoever can reach the port.
      '';
    };

    models = lib.mkOption {
      type = lib.types.attrsOf modelType;
      description = ''
        Video models by the id clients ask for. Wan 2.2 TI2V-5B is always
        there as "wan2.2-ti2v-5b"; models set here are added beside it.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    services.comfyui-video-api.models."wan2.2-ti2v-5b" = {
      workflow = lib.mkDefault "${workflows}/wan22-ti2v-5b.json";
      imageWorkflow = lib.mkDefault "${workflows}/wan22-ti2v-5b-i2v.json";
    };

    assertions = [
      {
        assertion = cfg.models != { };
        message = "services.comfyui-video-api.models is empty.";
      }
    ]
    ++ lib.mapAttrsToList (id: m: {
      assertion = m.workflow != null || m.imageWorkflow != null;
      message = "services.comfyui-video-api.models.${id} needs a workflow or an imageWorkflow.";
    }) cfg.models
    ++ lib.mapAttrsToList (id: m: {
      assertion =
        m.imageModel == null
        || (cfg.models ? ${m.imageModel} && cfg.models.${m.imageModel}.imageWorkflow != null);
      message = "services.comfyui-video-api.models.${id}.imageModel names no model with an imageWorkflow.";
    }) cfg.models
    ++ lib.mapAttrsToList (id: m: {
      assertion = m.maxChainedSeconds == null || m.imageWorkflow != null;
      message = "services.comfyui-video-api.models.${id}.maxChainedSeconds needs an imageWorkflow (later segments start from an image).";
    }) cfg.models
    ++ lib.mapAttrsToList (id: m: {
      assertion = lib.all (
        r: lib.all (slot: m.loraNodes ? ${slot}) (lib.attrNames r.loras)
      ) m.promptLoras;
      message = "services.comfyui-video-api.models.${id}.promptLoras uses a slot not in its loraNodes.";
    }) cfg.models;

    systemd.services.comfyui-video-api = {
      description = "OpenAI-style video API backed by ComfyUI";
      wantedBy = [ "multi-user.target" ];
      after = [ "network-online.target" ];
      wants = [ "network-online.target" ];
      # Takes chains' last frames and joins their segments.
      path = [ pkgs.ffmpeg-headless ];
      serviceConfig = {
        # The queue, the segments and finished videos (/var/lib/private/comfyui-video-api).
        StateDirectory = "comfyui-video-api";
        ExecStart = "${lib.getExe pkgs.comfyui-video-api} ${configFile}";
        EnvironmentFile = lib.mkIf (cfg.apiKeyFile != null) cfg.apiKeyFile;
        DynamicUser = true;
        Restart = "on-failure";
        RestartSec = 5;
        ProtectSystem = "strict";
        ProtectHome = true;
        PrivateTmp = true;
        NoNewPrivileges = true;
      };
    };
  };
}
