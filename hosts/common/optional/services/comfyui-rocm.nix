# A headless ComfyUI on an AMD (ROCm) GPU, run natively from pkgs/comfyui-rocm
# rather than in the NVIDIA-oriented container of ./comfyui. Meant as a render
# worker, such as a second server for comfyui-video-api. With fetchModels its
# model files come from my-sd-models' machineFiles for this host, kept outside
# the Nix store by file-fetcher, as on the ComfyUI hosts.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.comfyui-rocm;

  # ComfyUI's model folders, each searched under <modelsRoot>/linked.
  modelTypes = [
    "checkpoints"
    "clip_vision"
    "controlnet"
    "diffusion_models"
    "embeddings"
    "loras"
    "text_encoders"
    "unet"
    "upscale_models"
    "vae"
  ];
  linked = "${cfg.modelsRoot}/linked";

  extraModelPaths = pkgs.writeText "comfyui-rocm-extra-model-paths.yaml" ''
    linked:
      base_path: ${linked}
    ${lib.concatMapStrings (t: "  ${t}: ${t}\n") modelTypes}'';

  args = [
    "--base-directory"
    cfg.stateDir
    "--listen"
    cfg.listen
    "--port"
    (toString cfg.port)
    "--extra-model-paths-config"
    "${extraModelPaths}"
    "--disable-auto-launch"
  ]
  ++ cfg.extraArgs;
in
{
  options.services.comfyui-rocm = {
    enable = lib.mkEnableOption "ComfyUI on an AMD GPU through AMD's ROCm PyTorch wheels";

    package = lib.mkPackageOption pkgs "comfyui-rocm" { };

    listen = lib.mkOption {
      type = lib.types.str;
      default = "0.0.0.0";
      description = "Address to listen on.";
    };

    port = lib.mkOption {
      type = lib.types.port;
      default = 8188;
    };

    openFirewall = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Open the port, for clients on other hosts (ComfyUI has no authentication).";
    };

    stateDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/comfyui-rocm";
      description = "ComfyUI's base directory (input, output, user, custom_nodes) and its venv.";
    };

    modelsRoot = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/stable-diffusion/models";
      description = ''
        Model tree: ComfyUI reads <modelsRoot>/linked/<folder>, where
        fetchModels links the files it keeps in <modelsRoot>/fetched.
      '';
    };

    torchIndexUrl = lib.mkOption {
      type = lib.types.str;
      default = "https://rocm.nightlies.amd.com/v2/gfx1151/";
      example = "https://rocm.nightlies.amd.com/v2/gfx110X-all/";
      description = ''
        pip index of AMD's ROCm PyTorch wheels for this GPU's family. The
        default is gfx1151 (Ryzen AI Max / Strix Halo). Changing it rebuilds
        the venv at the next start.
      '';
    };

    environment = lib.mkOption {
      type = lib.types.attrsOf lib.types.str;
      default = {
        # AOTriton's flash attention for RDNA 3.5 is still marked experimental.
        TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL = "1";
      };
      description = "Environment of the ComfyUI process.";
    };

    extraArgs = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "--use-pytorch-cross-attention" ];
      description = "Further ComfyUI command-line arguments.";
    };

    fetchModels = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = ''
        Fetch this host's my-sd-models machineFiles into <modelsRoot>/fetched
        with file-fetcher and link them under <modelsRoot>/linked. Needs the
        civitai_key and huggingface_key secrets for gated downloads.
      '';
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        users.users.comfyui-rocm = {
          isSystemUser = true;
          group = "comfyui-rocm";
          home = cfg.stateDir;
          extraGroups = [
            "render"
            "video"
          ];
        };
        users.groups.comfyui-rocm = { };

        systemd.tmpfiles.rules = [
          "d ${cfg.stateDir} 0750 comfyui-rocm comfyui-rocm - -"
        ]
        ++ map (t: "d ${linked}/${t} 0755 root root - -") modelTypes;

        networking.firewall.allowedTCPPorts = lib.mkIf cfg.openFirewall [ cfg.port ];

        systemd.services.comfyui-rocm = {
          description = "ComfyUI (ROCm)";
          wantedBy = [ "multi-user.target" ];
          # The first start downloads the PyTorch wheels (several GB).
          wants = [ "network-online.target" ];
          after = [ "network-online.target" ];
          unitConfig.RequiresMountsFor = [
            cfg.stateDir
            cfg.modelsRoot
          ];
          environment = cfg.environment // {
            HOME = cfg.stateDir;
          };
          # The custom nodes are linked at each start rather than by tmpfiles:
          # where stateDir is a mount that appears at a switch (a newly
          # persisted directory), tmpfiles may run before it and its link be
          # hidden.
          preStart = ''
            mkdir -p ${cfg.stateDir}/custom_nodes
            ln -sfn ${cfg.package.ggufNodes} ${cfg.stateDir}/custom_nodes/ComfyUI-GGUF
          '';
          serviceConfig = {
            ExecStart = "${lib.getExe cfg.package} ${cfg.stateDir}/venv ${cfg.torchIndexUrl} ${lib.escapeShellArgs args}";
            User = "comfyui-rocm";
            Group = "comfyui-rocm";
            WorkingDirectory = cfg.stateDir;
            Restart = "on-failure";
            RestartSec = 30;
            # The FHS environment is a bubblewrap sandbox, which needs user
            # namespaces; so no PrivateUsers or RestrictNamespaces here.
            NoNewPrivileges = true;
          };
        };
      }

      (lib.mkIf cfg.fetchModels (
        let
          entries = lib.attrByPath [ config.networking.hostName ] [ ] pkgs.my-sd-models.machineFiles;
          linksFor =
            e:
            lib.concatMap (dir: map (n: "${linked}/${dir}/${n}") ([ e.name ] ++ e.extraLinkNames)) (
              lib.filter (dir: lib.elem dir modelTypes) e.installPaths
            );
          names = map (e: e.name) entries;
        in
        {
          assertions = [
            {
              assertion = lib.length (lib.unique names) == lib.length names;
              message = "services.comfyui-rocm.fetchModels: my-sd-models lists two different files named the same for ${config.networking.hostName}.";
            }
          ];

          sops.secrets."huggingface_key" = lib.mkDefault { };
          sops.secrets."civitai_key" = lib.mkDefault { };
          sops.templates."comfyui-rocm-model-keys".content = ''
            CIVITAI_API_TOKEN=${config.sops.placeholder."civitai_key"}
            HF_TOKEN=${config.sops.placeholder."huggingface_key"}
          '';

          services.file-fetcher = {
            enable = true;
            stateDir = lib.mkDefault "${cfg.modelsRoot}/fetched";
            environmentFile = config.sops.templates."comfyui-rocm-model-keys".path;
            auth = [
              {
                urlPattern = "^https://([^/]*\\.)?huggingface\\.co/";
                tokenVariable = "HF_TOKEN";
              }
              {
                urlPattern = "^https://([^/]*\\.)?civitai\\.(com|red)/";
                tokenVariable = "CIVITAI_API_TOKEN";
              }
            ];
            files = lib.listToAttrs (
              map (e: {
                inherit (e) name;
                value = {
                  links = linksFor e;
                }
                // (
                  if e ? path then
                    { inherit (e) path; }
                  else
                    {
                      inherit (e) url sha256;
                      fileName = e.name;
                    }
                );
              }) entries
            );
          };
        }
      ))
    ]
  );
}
