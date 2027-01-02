###############################################################################
#
#  Smeagol - Desktop
#  NixOS running on Personal AMD Desktop Machine - Dual Booting
#
###############################################################################

{
  inputs,
  pkgs,
  lib,
  configLib,
  config,
  configVars,
  ...
}:
let
  stashDir = config.services.stash.dataDir;
  stashPath = "${stashDir}/data/data.dat";
  presetFile = builtins.path { path = ./MyVRAV1s.json; };
in
{
  imports = [
    ######################## Every Host Needs This ############################
    ./hardware-configuration.nix # Note that this only describes WSL stuff!

    ########################## Hardware Modules ###############################
    # No hardware to define!

    ########################### Impermanence ##################################
    ./persistence.nix
  ]
  ++ (map configLib.relativeToRoot [
    #################### Required Configs ####################
    "hosts/common/core"

    #################### Host-specific Optional Configs ####################
    "hosts/common/optional/boot/regular_boot.nix" # Don't use with Lanzaboote!
    "hosts/common/optional/gpg-agent.nix" # GPG-Agent with SSH support
    "hosts/common/optional/homelab-ca.nix" # Install homelab CA certificate
    "hosts/common/optional/homelab-status-page.nix" # Homelab status page
    "hosts/common/optional/services/homelab-beszel-agent.nix" # Homelab Beszel monitoring agent
    "hosts/common/optional/services/agent-target.nix" # SSH account for the homelab's agents
    "hosts/common/optional/services/comfyui/default.nix"
    "hosts/common/optional/services/comfyui-video-api.nix" # Open WebUI's video generation, rendered by ComfyUI
    "hosts/common/optional/services/transcode-memory-boost.nix" # more memory for an encode while ComfyUI is idle
    "hosts/common/optional/services/docker.nix"
    "hosts/common/optional/services/komodo-periphery.nix" # containers visible in Komodo (feanor)
    "hosts/common/optional/services/docker/invokeai.nix"
    "hosts/common/optional/services/flatpak.nix"
    "hosts/common/optional/services/oauth2-proxy.nix"
    "hosts/common/optional/services/comin.nix" # follows this repo's main branch from GitHub and switches to it
    "hosts/common/optional/services/openssh.nix"
    "hosts/common/optional/services/pipewire.nix" # audio
    "hosts/common/optional/services/printing.nix"
    "hosts/common/optional/services/stash.nix"
    "hosts/common/optional/services/systemd-failure-pushover.nix"
    "hosts/common/optional/services/whisparr-eros.nix"
    "hosts/common/optional/services/work-block.nix"
    "hosts/common/optional/cross-compiling.nix"
    "hosts/common/optional/direnv.nix"
    # VR (Jovian + WiVRn) removed 2026-12-12 until a Steam Frame arrives; the old
    # setup is at commit 488ea05 (jovian.nix, services/wivrn.nix, logindhelper.nix).
    "hosts/common/optional/plasma6-on-demand.nix" # no display manager; `start-kde` from a console
    "hosts/common/optional/nvidia.nix"
    "hosts/common/optional/nvtop.nix"
    "hosts/common/optional/scanning.nix"
    "hosts/common/optional/stylix.nix"
    "hosts/common/optional/stylix-cursor.nix"
    "hosts/common/optional/bluetooth.nix"
    "hosts/common/optional/foreign-binaries.nix"
    "hosts/common/optional/steam.nix"

    #################### Users to Create ####################
    # "home/${configVars.username}/persistence/smeagol.nix"
    "hosts/common/users/${configVars.username}"
  ]);

  # Send alerts on systemd service failures
  services.systemd-failure-alert.additional-services = [
    "comfyui"
    "arion-comfyui-docker"
    "comfyui-video-api"
    "arion-invokeai"
    "nzbget"
    "nzbget-to-management"
    "oauth2-proxy-comfyui"
    "oauth2-proxy-comfyuimini"
    "oauth2-proxy-invokeai"
    "stash"
    "stash-vr-local"
    "stash-vr-external"
    "whisparr-eros"
    "work-block"
  ];

  # Limit systemd journal size to prevent disk space issues
  services.journald.settings.Journal = {
    SystemMaxUse = "500M";
    SystemMaxFileSize = "50M";
  };

  # NzbGet Server - Current module is very bert-centric
  services.nzbget.enable = true;
  # Pause downloads when DestDir/InterDir (on the Insignia array, the same disk
  # the transcoder uses) have less than this many megabytes free. 102400 is
  # 100 GiB: room for one large unpack plus an encode. The UI conf's 250 MB
  # does not survive this; -o overrides it.
  services.nzbget.settings.DiskSpace = 102400;
  systemd.services.nzbget.path = with pkgs; [
    unrar
    unzip
    xz
    bzip2
    gnutar
    p7zip
    (pkgs.python3.withPackages (
      p: with p; [
        requests
        pandas
        configparser
      ]
    ))
    ffmpeg
  ];
  # These services keep their working data on Insignia array subvolumes
  # (hardware-configuration.nix), which can finish mounting a few seconds
  # after the services start. nzbget's MainDir is set only in its UI-edited
  # nzbget.conf, so nothing told systemd it needs the array: on 2026-12-12 it
  # started 2s before /var/lib/stash/data mounted, read the empty directory
  # underneath, and came up with an empty queue (the real one was intact).
  # The mounts are nofail, so without the array these now fail to start
  # instead of running against the root filesystem.
  systemd.services.nzbget.unitConfig.RequiresMountsFor = [ "${stashDir}/data" ];
  systemd.services.nzbget-to-management.unitConfig.RequiresMountsFor = [ "${stashDir}/data" ];
  systemd.services.stash.unitConfig.RequiresMountsFor = [ "${stashDir}/data" ];
  # The Insignia enclosure is bus-powered and browns out on the USB-A ports;
  # on 2026-12-13 it crashed the chipset USB controller twice during boot
  # ("HC died"), leaving every port on it dead and the array unmounted. It is
  # now behind a powered hub on that controller's USB-C port, where it can
  # still take minutes to set up (it first appeared 4 min into the 11:18 boot,
  # after the mounts had given up). This resets the controller if it dies or
  # the array is missing, and brings up the mounts and services once it shows.
  services.xhci-recovery = {
    enable = true;
    controllers = [ "0000:05:00.0" ]; # AMD 500 Series chipset xHCI
    devices = [ "/dev/disk/by-label/Insignia" ];
  };
  systemd.services.stash-video-conversion.unitConfig.RequiresMountsFor = [
    "/var/lib/stash-video-conversion"
  ];
  # When RAM runs out, kill a HandBrake encode (it retries next cycle) rather
  # than ComfyUI, which holds ~30 GB for a video render. On 2026-12-14 a deploy
  # restarted both transcoders mid-render; their two encodes took 28 GB and the
  # kernel killed ComfyUI, losing its queue.
  systemd.services.nzbget-to-management.serviceConfig.OOMScoreAdjust = 500;
  systemd.services.stash-video-convert.serviceConfig.OOMScoreAdjust = 500;

  # 2026-12-18: the 08:05 boot hung. Two encodes ran at once (~24.8 GB and
  # ~12.1 GB RSS) beside ComfyUI with swap near empty, and the machine
  # stalled in reclaim instead of killing an encode. So each transcoder unit
  # is capped, and the two pipelines share one lock (at most one encode at a
  # time). Both units carry OOMScoreAdjust=500 (above), so when memory does
  # run short the kernel kills an encode, not ComfyUI or sshd.
  #
  # The caps come from the largest HandBrake OOM kill in the journal, not the
  # latest: 31 kills between Dec 14 and Dec 18, anon-rss 6.5-28.07 GiB; the
  # largest 28.07 GiB (Dec 16 08:29, pid 1966697), then 27.92 GiB (Dec 17
  # 07:43). A cap below those would kill such files on every pass.
  # MemoryHigh=28G reclaims gently just under the largest; MemoryMax=29G
  # leaves ~0.9 GiB above it.
  #
  # Fit in smeagol's 57.9 GiB: encode 29 GiB + ComfyUI's peak 24.46 GiB
  # (6,411,105 4-KiB pages, Dec 16 20:44) + the rest ~3.9 GiB (Whisparr,
  # invokeai-web, nix, ffmpeg workers, slab/shmem) = 57.4 GiB.
  services.nzbget-to-management.memoryHigh = "28G";
  services.nzbget-to-management.memoryMax = "29G";
  services.nzbget-to-management.sharedLockPath = "/var/lib/video-transcode.lock";
  # Image jobs (ComfyUI, InvokeAI, some started from other machines) can take
  # RAM at any time. Start an encode only with room for the full cap above,
  # and only with disk for the output; an OOM kill or a full disk counts as
  # an interruption, not a failed attempt. On 2026-12-22 a run of global OOM
  # kills used up all three attempts of two 8K files in minutes, and a full
  # disk on 2026-12-23 failed many more.
  services.nzbget-to-management.minAvailableMemoryGB = 28;
  services.nzbget-to-management.minFreeDiskGB = 20;
  services.stash-video-conversion.memoryHigh = "28G";
  services.stash-video-conversion.memoryMax = "29G";
  services.stash-video-conversion.sharedLockPath = "/var/lib/video-transcode.lock";
  # Same floors and reasoning as nzbget-to-management above.
  services.stash-video-conversion.minAvailableMemoryGB = 28;
  services.stash-video-conversion.minFreeDiskGB = 20;
  # 8K VR sources can need more than 29 GiB (one was OOM-killed at the cap on
  # 2026-12-19): while ComfyUI is idle, unload its models and let the encode
  # use what is free. Back to the caps above when ComfyUI gets work.
  services.transcode-memory-boost.enable = true;

  users.groups.media = { };
  users.users."${configVars.username}".extraGroups = [
    config.services.stash.group
    "comfyui-docker"
  ];
  users.users.${config.services.nzbget.user}.extraGroups =
    lib.optionals config.services.stash.enable
      [
        config.services.stash.group
        "media"
      ];
  users.users.${config.services.stash.user}.extraGroups =
    lib.optionals config.services.nzbget.enable
      [
        config.services.nzbget.group
        "media"
      ];
  systemd.tmpfiles.rules = [
    "d ${config.services.stash.dataDir}/data 775 ${config.services.stash.user} media - -"
    "d ${stashPath} 775 ${config.services.stash.user} media - -"
    "d ${stashPath}/av1 777 ${config.services.stash.user} media - -"
  ];
  services.stash.vr-helper.enable = true;
  services.stash.vr-helper.hosts.external.stashUrl =
    "https://${configVars.networking.subdomains.archerstash}.${configVars.domain}";
  services.stash.vr-helper.hosts.external.port = configVars.networking.ports.tcp.archerstashvr;

  # Stash library paths configuration
  services.stash.settings.stash =
    let
      regularPaths = paths: map (path: { inherit path; }) paths;
      imageOnlyPaths =
        paths:
        map (path: {
          inherit path;
          excludevideo = true;
        }) paths;
      videoOnlyPaths =
        paths:
        map (path: {
          inherit path;
          excludeimage = true;
        }) paths;
    in
    (regularPaths [
      "${stashPath}/av1"
      "${stashPath}/software"
      "${stashPath}/vr"
    ])
    ++ (imageOnlyPaths [ ])
    ++ (videoOnlyPaths [ ]);

  # Automatically transcode VR files
  services.nzbget-to-management.enable = true;
  services.nzbget-to-management.downloadedDestDir = "${stashPath}/vr";
  services.nzbget-to-management.unpackingDirName = "_unpack";
  services.nzbget-to-management.transcodingTempDir = "${stashPath}/transcoding";
  services.nzbget-to-management.finishedVideoDir = "${stashPath}/av1";
  services.nzbget-to-management.handbrakePresetJsonFilePath = "${presetFile}";
  services.nzbget-to-management.handbrakePreset = "MyVRAV1s";

  # Remote video conversion from stash server
  services.stash-video-conversion.enable = true;
  services.stash-video-conversion.graphqlEndpoint = "http://${configVars.networking.subnets.durin.ip}:${builtins.toString configVars.networking.ports.tcp.stash}/graphql";
  services.stash-video-conversion.remoteHost = configVars.networking.subnets.durin.ip;
  services.stash-video-conversion.remoteUser = configVars.username;
  services.stash-video-conversion.remoteUploadDir = "/arkenstone/stash/library/unorganized/_staging/finished";
  services.stash-video-conversion.remoteFileGroup = "media";
  services.stash-video-conversion.incomingDir = "/var/lib/stash-video-conversion/incoming";
  services.stash-video-conversion.transcodingDir = "/var/lib/stash-video-conversion/transcoding";
  services.stash-video-conversion.finishedDir = "/var/lib/stash-video-conversion/finished";
  services.stash-video-conversion.handbrakePresetJsonFilePath = "${presetFile}";
  services.stash-video-conversion.handbrakePreset = "MyVRAV1s";
  services.stash-video-conversion.perPageLimit = 50;

  # Secrets configuration
  sops.secrets."durin-stashapp-api-key" = { };
  sops.secrets."stash-video-rsync-key" = {
    key = "ssh/personal/root_only/stash-conversion"; # Passwordless key for automation
    mode = "0600";
    owner = config.services.stash-video-conversion.user;
    group = config.services.stash-video-conversion.group;
  };
  sops.templates."stash-video-conversion.env".content = ''
    API_KEY=${config.sops.placeholder."durin-stashapp-api-key"}
    SSH_KEY_PATH=${config.sops.secrets."stash-video-rsync-key".path}
  '';
  services.stash-video-conversion.environmentFile =
    config.sops.templates."stash-video-conversion.env".path;

  # /var/lib/docker is a btrfs subvolume on the Insignia array. If it fails to
  # mount, Docker would happily build a new image store on the root filesystem
  # instead and fill it, so make the daemon depend on the mount being there.
  systemd.services.docker.unitConfig.RequiresMountsFor = "/var/lib/docker";

  # ComfyUI Configuration
  # Use Docker backend instead of native
  services.comfyui.useDocker = true;
  services.comfyui.comfyuimini.enable = true;

  # Disable native customNodes since we're using Docker
  # (avoids Python 3.13 incompatibility with codeformer/basicsr in nixified-ai custom nodes)
  # Models are still needed for the symlinker to work
  services.comfyui.customNodes = lib.mkForce [ ];

  # Docker-specific configuration
  # jamesbrink/comfyui was abandoned at ComfyUI 0.3.34 (May 2025), which is old
  # enough that node packs now fail on it (kjnodes wants comfy_api.latest).
  # mmartial's image keeps ComfyUI as a git checkout in the run volume instead
  # of baking it in, so the app updates independently of the image.
  services.comfyui.docker.image = "mmartial/comfyui-nvidia-docker";
  services.comfyui.docker.version = "ubuntu24_cuda12.9-20261129";
  services.comfyui.docker.workingDir = "/var/lib/comfyui-docker";

  # Single-user box behind oauth2-proxy, so let the Manager UI install freely.
  services.comfyui.docker.allowGitUrlInstall = true;
  services.comfyui.docker.allowPipInstall = true;

  # ComfyUI core's "install missing packs" flow now drives the new Manager
  # (a comfyui_manager pip package plus --enable-manager) rather than the
  # ComfyUI-Manager custom node, and refuses to install anything without it.
  services.comfyui.docker.useNewManager = true;

  # The image only forces SECURITY_LEVEL=weak for the allow* flags above when
  # useNewManager is false, so state it outright - otherwise enabling the new
  # Manager would quietly drop us to 'normal' and block git-URL installs.
  services.comfyui.docker.securityLevel = "weak";
  services.comfyui.docker.environment = {
    CLI_ARGS = "--preview-method auto";
    DIRECT_ADDRESS = "${configVars.networking.subnets.smeagol.ip}:${builtins.toString config.services.comfyui.docker.port}";
    DIRECT_ADDRESS_GET_WAN = "false";
    WEB_ENABLE_AUTH = "false";
  };

  # Deliberately empty. The current image runs ComfyUI out of a venv created in
  # the run volume with a plain `python3 -m venv` - no --system-site-packages -
  # so anything baked into the image's own site-packages is invisible to it.
  # Custom node dependencies now install into that venv, which persists on the
  # host, so the problem this list used to work around is gone. Leaving it empty
  # also keeps buildFromSource off and uses the upstream image unmodified.
  services.comfyui.docker.additionalPipPackages = [ ];

  # Declaratively install custom nodes
  # These will be automatically installed on boot if not present
  # You can still manually install more via ComfyUI Manager!
  # NOTE: Temporarily disabled to get ComfyUI running quickly
  # Some nodes (esp. ComfyUI-Impact-Pack) take 15+ minutes to build dependencies
  services.comfyui.docker.customNodes = [
    # Essential manager - ComfyUI-Manager is recommended for managing nodes via UI
    # "https://github.com/ltdrdata/ComfyUI-Manager"

    # # Video nodes
    # "https://github.com/kijai/ComfyUI-HunyuanVideoWrapper" # Wanx 2.1 / Hunyuan Video
    # "https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite"

    # # Utility nodes
    # "https://github.com/Acly/comfyui-inpaint-nodes" # Inpainting nodes
    # "https://github.com/agilly1989/ComfyUI_agilly1989_motorway" # Motorway nodes
    # "https://github.com/audioscavenger/save-image-extended-comfyui" # Extended save options
    # "https://github.com/chrisfreilich/virtuoso-nodes" # Virtuoso nodes
    # "https://github.com/city96/ComfyUI-GGUF" # GGUF model support
    # "https://github.com/cubiq/ComfyUI_essentials" # Essential utilities
    # "https://github.com/EllangoK/ComfyUI-post-processing-nodes" # Post-processing
    # "https://github.com/Fannovel16/ComfyUI-Frame-Interpolation" # Frame interpolation
    # "https://github.com/kijai/ComfyUI-KJNodes" # KJ Nodes
    # "https://github.com/pythongosssss/ComfyUI-Custom-Scripts" # Custom scripts
    # "https://github.com/rgthree/rgthree-comfy" # rgthree utilities
    # "https://github.com/sipherxyz/comfyui-art-venture" # Art Venture
    # "https://github.com/space-nuko/ComfyUI-OpenPose-Editor" # OpenPose editor
    # "https://github.com/Tropfchen/ComfyUI-yaResolutionSelector" # Resolution selector
    # "https://github.com/WASasquatch/was-node-suite-comfyui" # WAS Node Suite
    # "https://github.com/Kosinkadink/ComfyUI-AnimateDiff-Evolved"

    # # Heavy nodes (VERY slow to install - 15+ minutes each):
    # "https://github.com/kijai/ComfyUI-segment-anything-2" # Segment Anything 2 (requires sam2)
    # "https://github.com/ltdrdata/ComfyUI-Impact-Pack" # Impact Pack (requires sam2)
    # "https://github.com/lquesada/ComfyUI-Inpaint-CropAndStitch" # Crop and stitch
  ];

  # Declaratively download workflow files
  # Key = filename to save as, Value = URL to download from
  # You can still manually create/import workflows via ComfyUI UI!
  services.comfyui.docker.workflows = {
    # Hunyuan Video workflows (uncomment to enable):
    # Note: These require the Hunyuan models to be installed first!

    # Example workflows from various sources:
    # "hunyuan-text2video-basic.json" = "https://civitai.com/api/download/models/1375389";  # CivitAI: ComfyTinker's basic T2V
    # "hunyuan-image2video-fast.json" = "https://civitai.com/api/download/models/1328592";  # CivitAI: Fast I2V workflow

    # Alternative sources for workflows:
    # - OpenArt.ai: Search "hunyuan video" and export workflow as JSON
    # - GitHub: Check kijai/ComfyUI-HunyuanVideoWrapper for example workflows
    # - ComfyUI Wiki: docs.comfy.org has tutorial workflows
    # - Your own: Create in UI and export via "Save (API Format)"

    # To add custom workflows:
    # 1. Find or create a workflow
    # 2. If from web, get direct download URL or API endpoint
    # 3. Add here with descriptive filename
    # 4. Your CivitAI and HuggingFace keys will be used automatically
    # "wanx-2.1-i2v-720P.json" = "URL_HERE";
  };

  # Symlink paths for declarative model management (works with both native and Docker)
  services.comfyui.symlinkPaths = {
    checkpoints = "/var/lib/stable-diffusion/models/linked/checkpoints";
    clip_vision = "/var/lib/stable-diffusion/models/linked/clip_vision";
    controlnet = "/var/lib/stable-diffusion/models/linked/controlnet";
    diffusion_models = "/var/lib/stable-diffusion/models/linked/diffusion_models";
    embeddings = "/var/lib/stable-diffusion/models/linked/embeddings";
    loras = "/var/lib/stable-diffusion/models/linked/loras";
    model_patches = "/var/lib/stable-diffusion/models/linked/model_patches";
    text_encoders = "/var/lib/stable-diffusion/models/linked/text_encoders";
    unet = "/var/lib/stable-diffusion/models/linked/unet";
    upscale_models = "/var/lib/stable-diffusion/models/linked/upscale_models";
    vae = "/var/lib/stable-diffusion/models/linked/vae";
  };
  # Model files live outside the Nix store, under
  # /var/lib/stable-diffusion/models/fetched (see fetchModels). Watch progress
  # with: journalctl -fu file-fetcher
  services.comfyui.fetchModels = true;
  services.comfyui-video-api = {
    enable = true;
    # This host's ComfyUI renders the videos. Bill's (services.comfyui-rocm)
    # takes twice as long a clip and slows Lemonade there to a third while it
    # renders (2026-12-28), so it only takes work that has waited two hours,
    # and unloads when done.
    comfyuiUrls = [ "http://127.0.0.1:${toString config.services.comfyui.docker.port}" ];
    overflowUrls = [ "http://bill.${configVars.homeLanDomain}:8188" ];
    overflowAfterMinutes = 120;
    # Open WebUI asks for its default model (the 5B); image-to-video goes to
    # the 14B below instead, text-only requests stay on the 5B.
    models."wan2.2-ti2v-5b".imageModel = "wan2.2-i2v-a14b-fast-move";
    # Wan 2.2 14B image-to-video, 16 fps; needs ~31 GB of RAM beside ComfyUI,
    # so empty InvokeAI's model cache if both are busy. Its model files,
    # sampler settings, prompt LoRA rules and prompt suffix live in
    # my-sd-models' video/ (private); this keeps the workflow plumbing.
    models."wan2.2-i2v-a14b-fast-move" =
      import "${inputs.my-sd-models}/video/wan22-i2v-a14b-fast-move.nix"
      // {
        imageWorkflow = "${pkgs.comfyui-video-api.workflows}/wan22-i2v-a14b.json";
        fps = 16;
        sizeMultiple = 16;
        # At this size a 5 s clip peaks at 7.9 GB of the 3080's 10 GB and a
        # 7 s one at 7.2 GB (~15 min here, ~40 on bill); clips past ~7 s
        # lose contrast and detail.
        maxPixels = 832 * 656;
        maxSeconds = 7;
        # Longer videos are 5 s segments, each from the last frame of the one
        # before: Wan holds together for about 5-7 s at a time.
        maxChainedSeconds = 30;
        segmentSeconds = 5;
        # The nodes whose model input the prompt LoRAs go in front of.
        loraNodes = {
          high = "104";
          low = "103";
        };
      };
  };

  # InvokeAI stuff
  services.invokeai.workingDir = "/var/lib/stable-diffusion";
  services.invokeai.settings.enable_partial_loading = true;
  services.invokeai.settings.pytorch_cuda_alloc_conf = "backend:cudaMallocAsync";
  services.invokeai.settings.max_cache_ram_gb = 40.0;
  services.invokeai.settings.device_working_mem_gb = 3.0;
  # No InvokeAI sign-in: outside access already goes through Kanidm
  # (oauth2-proxy-invokeai), and barliman's image-prompt-loop calls the API
  # over the LAN without credentials.
  services.invokeai.settings.multiuser = false;
  sops.templates."invokeai-secrets.env" = {
    content = ''
      INVOKEAI_REMOTE_API_TOKENS=${
        builtins.toJSON [
          {
            url_regex = "civitai.com";
            token = config.sops.placeholder."civitai_key";
          }
          {
            url_regex = "huggingface";
            token = config.sops.placeholder."huggingface_key";
          }
        ]
      }
    '';
    mode = "777";
  };
  services.invokeai.additionalEnvironmentFile = config.sops.templates."invokeai-secrets.env".path;

  # Runs unattended services; never sleep.
  systemd.targets.suspend.enable = lib.mkForce false;

  # The networking hostname is used in a lot of places, such as secret retrieval!
  networking = {
    hostName = "smeagol";
    networkmanager.enable = true;
    enableIPv6 = true;
    firewall.enable = false;
  };

  environment.systemPackages = with pkgs; [
    appimage-run
    glibcLocales
    gparted
    gnumake
    nodejs
    p7zip
    yt-dlp
    samba
    screen
    unrar
    unzip
    neovim
    wget
    libation
    google-chrome
  ];

  # AppArmor was disabled because it conflicted with Jovian (no longer imported);
  # left off until turning it back on has been tested.
  security.apparmor.enable = false;

  # Homelab Beszel monitoring - GPU and Docker monitoring
  # Homelab Beszel monitoring - filesystems and GPU auto-detected
  # services.homelab-beszel-agent = { };

  # Links on this host's homelab status page.
  services.homelab-status-page.localServices = [
    "archerstash"
    "archerstashvr"
    "comfyui"
    "comfyuimini"
    "invokeai"
    "whisparr-eros"
  ];

  # Whisparr-Eros here is the VR instance; the published public route points
  # at durin's instance. If this instance is ever reached through estel's
  # Kanidm oauth2-proxy, that proxy injects Basic credentials after login.
  # Whisparr-Eros 3.5 rejects Basic ("no longer supported, switch to Forms";
  # its config API refuses it and it rewrites config.xml on start), so it
  # still shows its own login page after Kanidm. If Basic is ever accepted
  # again, switching it in the app is enough.

  system.stateVersion = "25.05";

  users.users.root.initialHashedPassword = "$y$j9T$kJlllzou9ACSf/q6LFgPi.$A49llCkktVbbfOHVvdjSRnPD27.jg4xSYaLlG5p9t5A";

  # SSH account for the homelab's agents (from barliman's agent-worker).
  # Logs only; never the docker group, which is root. Also a training host for
  # small, fast runs on the NVIDIA GPU (its device nodes are open to all
  # users; 10 GB of VRAM, shared with ComfyUI/InvokeAI and the desktop): a work
  # directory on the big NVMe (/persist is nearly full), and jobs that outlive
  # a card, capped at 24G of system memory. uid pinned at its current value.
  services.agent-target = {
    groups = [ "systemd-journal" ];
    writablePaths = [ "/mnt/e/agent-jobs" ];
    uid = 1001;
    persistentJobs = true;
    jobMemoryMax = "24G";
    # smeagol has no Lemonade; its jobs use bill's.
    lemonadeHost = "bill";
  };
}
