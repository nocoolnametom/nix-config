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
#   * compare hardware-configuration.nix with nixos-generate-config's output.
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

    ########################### Impermanence ##################################
    ./persistence.nix
  ]
  ++ (map configLib.relativeToRoot [
    #################### Required Configs ####################
    "hosts/common/core"

    #################### Host-specific Optional Configs ####################
    "hosts/common/optional/boot/regular_boot.nix" # Don't use with Lanzaboote!
    "hosts/common/optional/homelab-ca.nix" # Install homelab CA certificate
    # Disabled until nix-secrets has homelab-ssl/bill/{key,cert} (its TLS cert
    # for bill.<homeLanDomain>, signed by the homelab CA): the module always
    # declares both, and validateSopsFiles fails the build without them.
    # "hosts/common/optional/homelab-status-page.nix" # Homelab status page
    "hosts/common/optional/services/homelab-beszel-agent.nix" # Homelab Beszel monitoring agent
    "hosts/common/optional/gpg-agent.nix"
    "hosts/common/optional/services/comin.nix" # follows this repo's main branch from GitHub and switches to it
    "hosts/common/optional/services/lemonade.nix" # Lemonade wiring: catalog, keys, snapshots
    "hosts/common/optional/services/openssh.nix"
    "hosts/common/optional/services/systemd-failure-pushover.nix"
    "hosts/common/optional/amd-unified-memory.nix" # GPU memory limit (option set below)
    "hosts/common/optional/amdgpu_top.nix"
    "hosts/common/optional/nvtop.nix"
    "hosts/common/optional/llama-cpp.nix" # llama.cpp CLI tools (Vulkan)
    "hosts/common/optional/llmfit.nix" # LLM fit estimates, told the real GPU limit

    #################### Users to Create ####################
    "hosts/common/users/${configVars.username}"
  ]);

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
  # and leaves ~22 GiB for the OS and remote Nix builds. It is a ceiling, not
  # a reservation: with no model loaded, builds can use all of it.
  hardware.amdUnifiedMemory.gpuMemoryGiB = 168;
  hardware.amdUnifiedMemory.systemMemoryGiB = 190; # TODO: confirm with `free -g` on first boot

  # Same AMD AI stack as barliman, minus what bill doesn't need: no Strata
  # (barliman runs the small packed Flash-Next; bill serves the full GGUF),
  # no image generation (barliman has it).
  hardware.amd-npu = {
    enable = true;
    gpuTarget = "gfx1151"; # TODO: confirm with `rocminfo` on first boot
    enableNPU = true; # XDNA NPU: kernel module, XRT, udev, memlock
    enableFastFlowLM = true;
    enableLemonade = true;
    enableROCm = true;
    enableVulkan = true;
    enableVllm = false; # llama.cpp only, as on barliman (see there)

    lemonade.settings = {
      # Two big models at once is already ~180 GB; let eviction handle the rest
      max_loaded_models = 2;
      auto_evict = true;
      auto_evict_threshold_pct = 0.90;
    };
  };

  # Context windows for the big models (Lemonade's own default is smaller).
  # barliman's Hermes is told the planning model's window in
  # home/tdoggett/barliman.nix (billContextLength); keep the two equal.
  hardware.amd-npu.lemonade.recipeOptions = {
    "builtin.Qwen3.5-122B-A10B-MTP-GGUF".ctx_size = 131072;
    "builtin.gpt-oss-120b-mxfp-GGUF".ctx_size = 131072;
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
}
