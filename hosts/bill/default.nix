###############################################################################
#
#  Bill - big-model server
#  Framework Desktop, Ryzen AI Max+ PRO 495, 192 GB unified memory. Headless.
#
#  Serves the large models through Lemonade (catalog in my-sd-models'
#  machineLemonadeModels/bill.nix); barliman keeps Hermes and the agent
#  sandbox and reaches bill's Lemonade over the LAN. Also a Nix remote builder
#  for the other machines (hosts/common/optional/nix-remote-builders.nix).
#
#  First boot checklist (things only the real machine can tell us):
#   * `rocminfo | grep gfx` must say gfx1151. nix-amd-ai only builds for
#     gfx1150/gfx1151; if the PRO 495 reports something else, the ROCm
#     backend needs a nix-amd-ai update (Vulkan still works).
#   * `free -g` "total" -> hardware.amdUnifiedMemory.systemMemoryGiB, after
#     setting the BIOS iGPU memory (UMA frame buffer) to its minimum.
#   * confirm the installed SSH host key can decrypt the host's SOPS secrets.
#
###############################################################################

{
  inputs,
  pkgs,
  lib,
  configLib,
  configVars,
  ...
}:
{
  imports = [
    ######################## Every Host Needs This ############################
    ./hardware-configuration.nix

    ########################## Hardware Modules ###############################
    # nixos-hardware has no 400-series module yet; the board, firmware quirks
    # and APU family are the same as the 300 series.
    inputs.hardware.nixosModules.framework-desktop-amd-ai-max-300-series
    inputs.nix-amd-ai.nixosModules.default

    ############################ Lanzaboote ###################################
    inputs.lanzaboote.nixosModules.lanzaboote

    ./persistence.nix
  ]
  ++ (map configLib.relativeToRoot [
    #################### Required Configs ####################
    "hosts/common/core"

    #################### Host-specific Optional Configs ####################
    "hosts/common/optional/lanzaboote.nix" # Lanzaboote Secure Bootloader
    "hosts/common/optional/homelab-ca.nix" # Install homelab CA certificate
    "hosts/common/optional/home-wifi.nix" # Declarative home Wi-Fi profile, the fallback to Ethernet
    "hosts/common/optional/wifi-watchdog.nix" # Reconnect Wi-Fi; options set below
    # Disabled until nix-secrets has homelab-ssl/bill/{key,cert} (its TLS cert
    # for bill.<homeLanDomain>, signed by the homelab CA): the module always
    # declares both, and validateSopsFiles fails the build without them.
    # "hosts/common/optional/homelab-status-page.nix" # Homelab status page
    "hosts/common/optional/services/homelab-beszel-agent.nix" # Homelab Beszel monitoring agent
    "hosts/common/optional/gpg-agent.nix"
    "hosts/common/optional/services/comin.nix" # follows this repo's main branch from GitHub and switches to it
    "hosts/common/optional/services/lemonade.nix" # Lemonade wiring: catalog, keys, snapshots
    "hosts/common/optional/services/comfyui-rocm.nix" # ComfyUI render worker for smeagol's video API
    "hosts/common/optional/services/openssh.nix"
    "hosts/common/optional/services/agent-target.nix" # SSH account for the homelab's agents (training jobs)
    "hosts/common/optional/services/cbz-summary-batch.nix" # build-cbz-summary over feanor's manga library (Magiv3 on the GPU)
    "hosts/common/optional/services/systemd-failure-pushover.nix"
    "hosts/common/optional/amd-unified-memory.nix" # GPU memory limit (option set below)
    "hosts/common/optional/amdgpu_top.nix"
    "hosts/common/optional/nvtop.nix"
    "hosts/common/optional/llama-cpp.nix" # llama.cpp CLI tools (Vulkan)
    "hosts/common/optional/llama-cpp-bleeding.nix" # all llama.cpp builds on master's source, for Qwen 4 (temporary)
    "hosts/common/optional/llmfit.nix" # LLM fit estimates, told the real GPU limit

    #################### Users to Create ####################
    "hosts/common/users/${configVars.username}"
  ]);

  # The installer uses a separate LUKS partition for swap. Both volumes retain
  # their passphrases as a fallback for TPM unlock.
  boot.initrd.luks.devices.cryptswap.device =
    "/dev/disk/by-uuid/e2b288b1-4658-420f-9635-111b01dc57d7";

  boot.lanzaboote.configurationLimit = 4;
  # This firmware's event log causes pcrlock to drop PCRs 4 and 7.
  # Root and swap use manually enrolled PCR 7 TPM tokens instead.
  boot.lanzaboote.measuredBoot.enable = false;

  services.fwupd.enable = true;
  hardware.amdgpu.initrd.enable = true;
  hardware.graphics.extraPackages = with pkgs.rocmPackages; [
    clr
    clr.icd
    rocblas
    rocrand
    rocsolver
    rocminfo
    rocm-runtime
    rocm-smi
    rpp
    pkgs.libdrm
  ];
  environment.variables.ROCM_PATH = "${pkgs.rocmPackages.clr}";

  # ROCm instead of CUDA: AMD APU
  hardware.nvidia-container-toolkit.enable = lib.mkForce false;
  nixpkgs.config.cudaSupport = lib.mkForce false;
  nixpkgs.config.cudnnSupport = lib.mkForce false;
  nixpkgs.config.rocmSupport = true;
  # nix-amd-ai pins a different whisper-cpp than this nixpkgs ffmpeg-full
  # expects for --enable-whisper (same workaround as barliman).
  nixpkgs.overlays = [
    (final: prev: {
      ffmpeg-full = prev.ffmpeg-full.override { withWhisper = false; };
    })
  ];

  # Let the iGPU borrow most of the 192 GB. ONLY together with the BIOS iGPU
  # memory at its minimum - see hosts/common/optional/amd-unified-memory.nix.
  # 168 GiB fits the largest catalog models (~115-160 GB) with their KV cache,
  # and leaves ~20 GiB for the OS and remote Nix builds. It is a ceiling, not
  # a reservation: with no model loaded, builds can use all of it.
  hardware.amdUnifiedMemory.gpuMemoryGiB = 168;
  hardware.amdUnifiedMemory.systemMemoryGiB = 188; # `free -g` with minimum BIOS UMA

  # Same AMD AI stack as barliman, minus what bill doesn't need: no Strata
  # (barliman runs the small packed Flash-Next; bill serves the full GGUF),
  # no image generation (barliman has it).
  hardware.amd-npu = {
    enable = true;
    gpuTarget = "gfx1151"; # Ryzen AI Max+ PRO 495 / Radeon 8065S: same GPU as barliman (rocminfo)
    enableNPU = true; # XDNA NPU: kernel module, XRT, udev, memlock
    enableFastFlowLM = true;
    enableLemonade = true;
    enableROCm = true;
    enableVulkan = true;
    enableVllm = false; # llama.cpp only, as on barliman (see there)

    lemonade.settings = {
      # One large model (122B or 35B) at a time, for every client. Was 2: the
      # Hermes 27B and the Qwen4-35B Q8 loaded together left the OS too little
      # of the 188 GB (the kernel thrashed for ~20 min; llama-server stalled,
      # in-flight requests dropped), and a 35B loading behind the 122B + pinned
      # Clef OOM-killed the llama-server within a second of starting.
      # Clef (decision model) is no longer pinned or preloaded: it is declared
      # and downloaded, and its on-demand load is subject to this cap like any
      # other model, so a load behind the 122B must wait/evict rather than run
      # beside it. Verified here is only evaluation (the setting evaluates to
      # 1 and no lemonade-preload is declared); how Lemonade actually treats an
      # on-demand Clef load against max_loaded_models = 1 is not verified
      # offline and is left to live bill.
      #
      # Untested, but they might also help with this kind of stall:
      #  * a lower auto_evict_threshold_pct (e.g. 0.75). It may measure GPU
      #    memory, not system RAM, so it may not help at all.
      #  * a smaller hardware.amdUnifiedMemory.gpuMemoryGiB (above), leaving
      #    the OS more than ~20 GiB. Caps the largest models' context.
      max_loaded_models = 1;
      auto_evict = true;
      auto_evict_threshold_pct = 0.90;
      # nix-amd-ai seeds 0 ("no cutoff" for llama.cpp requests), but the Gufo
      # backend (gufo:rocm) reads the same value as its startup wait and gave
      # up at once: "Waiting for gufo to be ready (timeout: 0s)". An hour
      # starts it and caps llama.cpp requests at an hour; the longest seen
      # (a 122B judging run) took ~23 min. Gufo prefilled Qwen4 35B-A3B 3-5x
      # faster than llama.cpp on the same file here (2026-12-12).
      global_timeout = 3600;
    };
  };

  # Never let lemond-models delete "unlisted" models (nix-amd-ai's
  # pruneUnlistedModels), whatever else sets it. Its check compares the
  # declared names with `lemonade list`, whose table drops the `user.` prefix,
  # so every declared user.* model (the Hermes adapters, Inkling, Qwen4,
  # Clef-Flash, ...) would look unlisted and be deleted on every activation;
  # it would also delete registrations whose files declared models share, and
  # where Strata runs, its model, which nix-amd-ai registers outside
  # lemonade.models.
  # lemonade-check reports undeclared models instead; delete those by hand
  # (`lemonade delete <model>`).
  hardware.amd-npu.lemonade.pruneUnlistedModels = lib.mkOverride 0 false;

  # Context windows for the big models (Lemonade's own default is smaller).
  # barliman's Hermes is told the planning model's window in
  # home/tdoggett/common/optional/hermes (billContextLength); keep the two equal.
  hardware.amd-npu.lemonade.recipeOptions = {
    "builtin.Qwen3.5-122B-A10B-MTP-GGUF".ctx_size = 131072;
    # Hermes's worker model (billWorkerContextLength): two cards at once,
    # each up to 131072, sharing one cache (Lemonade's default is one
    # request at a time, so the second card would wait for the first).
    "builtin.gpt-oss-120b-mxfp-GGUF" = {
      ctx_size = 262144;
      llamacpp_args = "--flash-attn on --parallel 2 --kv-unified";
    };
    # Qwen4-35B-A3B: native 1M context, but 256K is a good default.
    # With 168 GiB GPU memory and ~60 GB for Q8_0 weights, 256K context
    # (~5.4 GB cache) leaves plenty of room. Can expand on-demand for
    # tasks that need longer context (docs/agent-tasks/qwen4-on-bill.md).
    "user.Qwen4-35B-A3B-Q8_0-GGUF".ctx_size = 262144;
  };

  # Remote builder: builds run whenever another machine asks, so keep them
  # from starving inference of CPU time and disk bandwidth.
  nix.daemonCPUSchedPolicy = "batch";
  nix.daemonIOSchedClass = "idle";

  systemd.sleep.settings.Sleep = {
    AllowSuspend = "no";
    AllowHibernation = "no";
    AllowHybridSleep = "no";
    AllowSuspendThenHibernate = "no";
  };

  # The networking hostname is used in a lot of places, such as secret retrieval!
  networking = {
    hostName = "bill";
    # Wired 5 GbE (RTL8126); NetworkManager just runs DHCP on it.
    networkmanager.enable = true;
    enableIPv6 = true;
    firewall.enable = true;
    firewall.allowPing = true;
  };

  # Wi-Fi is the fallback when the Ethernet cable is out. Same MediaTek MT7925
  # card as barliman, with the same problem: with no country set it kept
  # dropping its 5 GHz connection to try the router's 6 GHz access point,
  # failing, and coming back, every ~18 seconds (2026-12-04). Pin it to 5 GHz
  # and set the country, as on barliman.
  networking.wifiWatchdog = {
    driverModule = "mt7925e";
    disableDriverAspm = true;
    regulatoryDomain = "US";
  };
  networking.homeWifi.band = "a";

  # Prevent network disruption during system rebuilds
  systemd.services.NetworkManager.restartIfChanged = false;

  environment.systemPackages = with pkgs; [
    screen
    unzip
    neovim
    wget
  ];

  services.openssh.openFirewall = true;
  services.fail2ban.enable = true;

  system.stateVersion = "26.11";

  # The homelab agents' account (agent-target.nix), for model training on this
  # GPU: GPU device access (render, video), a persisted work directory (root
  # is wiped at boot; keep datasets, checkpoints and download caches there),
  # and jobs that outlive a card (`systemd-run --user`), capped at 64G of
  # system memory so Lemonade keeps room. GPU allocations on this unified-memory
  # APU may not count against that cap: size runs with Lemonade's models in mind.
  # A second ComfyUI for comfyui-video-api (on smeagol), which sends jobs to
  # whichever of the two is less busy. Slower per clip than smeagol's 3080 but
  # holds whole 14B video models in memory; its files come from my-sd-models'
  # machineModels/bill.nix. A video job holds about 30 GB beside Lemonade's
  # models while loaded.
  services.comfyui-rocm.enable = true;
  services.systemd-failure-alert.additional-services = [ "comfyui-rocm" ];

  # build-cbz-summary over feanor's manga library (cbz-summary-batch.nix): Magiv3
  # on this GPU, the screenplays with this host's Lemonade. Report mode, 50 books
  # per hand-started run of each stage, and sidecars only listed (dry run), until
  # the reports look right.
  services.cbz-summary-batch = {
    enable = true;
    magivDevice = "gpu";
  };

  services.agent-target = {
    groups = [
      "render"
      "video"
      "systemd-journal"
    ];
    writablePaths = [ "/persist/agent-jobs" ];
    uid = 1100;
    persistentJobs = true;
    jobMemoryMax = "64G";
    # Generation jobs (e.g. a writer and a critic model in a loop) call the
    # team's Lemonade here instead of loading a second copy of a model.
    lemonadeHost = "bill";
  };
}
