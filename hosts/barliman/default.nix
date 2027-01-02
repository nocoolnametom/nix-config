###############################################################################
#
#  Barliman - Desktop
#  NixOS running on Personal Framework Desktop Machine - Dual Booting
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
  billLemonadeApiBase = "http://${configVars.networking.subnets.bill.ip}:${toString configVars.networking.ports.tcp.lemonade}/api/v1";
  # Role models from my-sd-models (machinePrimaryLLMs/<host>.nix), checked
  # there against each host's Lemonade catalog.
  primaryLLMs = pkgs.my-sd-models.machinePrimaryLLMs.barliman;
  billPrimaryLLMs = pkgs.my-sd-models.machinePrimaryLLMs.bill;
  # As Lemonade lists it (no `user.`).
  billCodingModel = lib.removePrefix "user." billPrimaryLLMs.coding;
in
{
  imports = [
    ######################## Every Host Needs This ############################
    ./hardware-configuration.nix

    ########################## Hardware Modules ###############################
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
    "hosts/common/optional/homelab-status-page.nix" # Homelab status page
    "hosts/common/optional/services/homelab-beszel-agent.nix" # Homelab Beszel monitoring agent
    # "hosts/common/optional/lanzaboote.nix" # Lanzaboote Secure Bootloader
    "hosts/common/optional/gpg-agent.nix" # GPG-Agent with SSH support
    "hosts/common/optional/services/agent-worker.nix" # Low-privilege user for the coding agent's shell (PLAN.md)
    "hosts/common/optional/services/hermes-system.nix" # Hermes as a system service; off until services.hermes-system.enable
    # "hosts/common/optional/services/hermes-scouting-videos.nix" # replaced by the weekly pebble-scout chain (hermes-system.nix); its outstanding cards count toward capacity until done/archived
    "hosts/common/optional/services/hermes-ai-scout.nix" # weekly: what is new for the local AI setup, in the Hermes Inbox
    "hosts/common/optional/services/hermes-failure-reports.nix" # failed units: cards and a morning note
    "hosts/common/optional/services/hermes-trial-hold.nix" # no new cards while bill tries out a model at night
    "hosts/common/optional/services/hermes-pebble-inbox.nix" # Hermes Routine: finished or blocked Pebble videos go to the Hermes Inbox
    "hosts/common/optional/services/pebble-index-hermes-relay.nix" # Index 01 ring -> Hermes index01 webhook
    "hosts/common/optional/services/proton-bridge.nix" # Proton Mail Bridge on 127.0.0.1 for the Hermes mail profile
    "hosts/common/optional/services/hindsight.nix" # Local Hindsight memory server
    "hosts/common/optional/services/hindsight-backup.nix" # Its database, nightly to feanor
    "hosts/common/optional/services/comin.nix" # follows this repo's main branch from GitHub and switches to it
    "hosts/common/optional/services/openssh.nix"
    "hosts/common/optional/services/lemonade.nix" # Lemonade wiring: catalog, keys, snapshots
    "hosts/common/optional/services/olla.nix" # pool.<model>: shared models on whichever of barliman/bill is less busy
    "hosts/common/optional/services/open-webui.nix"
    "hosts/common/optional/services/obscura-web-loader.nix"
    "hosts/common/optional/services/podman.nix"
    "hosts/common/optional/services/systemd-failure-pushover.nix"
    "hosts/common/optional/home-wifi.nix" # Declarative home Wi-Fi profile (secrets from nix-secrets)
    "hosts/common/optional/wifi-watchdog.nix" # Reconnect Wi-Fi (no Ethernet here); options set below
    "hosts/common/optional/amd-unified-memory.nix" # GPU memory limit (option set below)
    "hosts/common/optional/amdgpu_top.nix"
    "hosts/common/optional/cross-compiling.nix"
    "hosts/common/optional/nix-remote-builders.nix" # offload builds to bill
    "hosts/common/optional/nvtop.nix"
    "hosts/common/optional/bluetooth.nix"
    "hosts/common/optional/foreign-binaries.nix"
    "hosts/common/optional/llama-cpp.nix" # llama.cpp CLI tools (Vulkan)
    "hosts/common/optional/services/model-trials.nix" # nightly trials of candidate models (options below)
    "hosts/common/optional/llmfit.nix" # LLM fit estimates, told the real GPU limit
    "hosts/common/optional/image-prompt-loop.nix" # ComfyUI/InvokeAI prompt refinement with vision models
    "hosts/common/optional/manga-photo.nix" # manga pages rebuilt as photorealistic comics on ComfyUI
    "hosts/common/optional/build-cbz-summary.nix" # CBZ comics into searchable screenplays (Magiv3 + bill's vision model)
    "hosts/common/optional/services/cbz-summary-batch.nix" # the same over feanor's whole manga library (options set below)

    #################### Users to Create ####################
    # "home/${configVars.username}/persistence/barliman.nix"
    "hosts/common/users/${configVars.username}"
  ]);

  # Caption model from my-sd-models' machinePrimaryLLMs/barliman.nix; the
  # critic is bill's Qwen4, through this Lemonade's `bill` cloud provider.
  programs.image-prompt-loop.captionModel = primaryLLMs.caption;
  programs.image-prompt-loop.criticModel = "bill.${lib.removePrefix "user." billPrimaryLLMs.critic}";
  # Hermes runs it too (its image-restyle skill), with a shared batch folder
  # inside its state directory, the only place its sandbox can write.
  programs.image-prompt-loop.users = [ "hermes" ];
  programs.image-prompt-loop.jobsDir = "/var/lib/hermes/image-jobs";
  programs.image-prompt-loop.jobsDirOwner = "hermes";

  # build-cbz-summary over feanor's manga library (cbz-summary-batch.nix): Magiv3
  # on this GPU, the screenplays with bill's Lemonade. Moved here from bill on
  # 2026-12-28: bill's GPU was full with its main model and video renders while
  # this one sat idle. Write mode: ComicInfo.xml and certain tags go back into
  # the books, sidecars (.magiv/, .screenplay/) beside them, and daily timers
  # start each stage, which then runs until its queue is empty (limit 0).
  # Flagged books: stateDir/flagged.jsonl and flagged.README.
  services.cbz-summary-batch = {
    enable = true;
    magivDevice = "gpu";
    sidecars = "write";
    mode = "write";
    limit = 0;
    # One book at a time: two would finish the library about a quarter sooner,
    # but with two Hermes cards running they fill bill's four sessions, and a
    # card then writes 28 tokens/s instead of 77 (bill's log, 2026-12-30).
    workers = 1;
    # Magiv3 does about 470 books a day, the screenplays about 200. Stopping
    # this far ahead leaves this GPU to Hermes's Inkling most of the time.
    magivMaxAhead = 1000;
    seriesCast = true; # link characters between the chapters of one directory
    seriesCastSecondPass = true; # record what each is called; name more of them
    # Finished books follow changes to the prompts, vocabulary, rules and models.
    refresh = [
      "magiv"
      "pages"
      "summary"
      "check"
      "tags"
      "names"
      "rules"
    ];
    # Bill's LLM ran at a third of its speed beside a video render (2026-12-28),
    # so the comics leave it to chat and Hermes meanwhile.
    waitForRendersAt = "http://${configVars.networking.subnets.bill.ip}:${toString configVars.networking.ports.tcp.comfyui}";
  };

  # Native OIDC login through Kanidm (Authentik retires with cirdan).
  services.ssoProvider.openwebui = "kanidm-oidc";
  services.obscuraWebLoader.enable = true;

  # Lemonade's /models endpoint reports custom IDs without their `user.` prefix.
  # Restricted models also require an Adults-only grant in Open WebUI; this
  # list alone is not an access control. Maintain Adults membership in Open
  # WebUI. Unclassified persona models are omitted. The music and sound-effect
  # pipes are installed and enabled separately in Open WebUI after their source
  # has been updated and the Bill endpoint has been deployed.
  #
  # Open WebUI keys its access grants by model ID, so a model that moves
  # between the hosts (and gains or loses `bill.`) needs its grant set again.
  services.open-webui.lemonadeChatModels = [
    "Llama-3.2-3B-Instruct-GGUF"
    # The default (below): the pinned Inkling copy every Hermes profile and
    # the screenshot reader already use, so chats here add no memory.
    "Inkling-2-Mini-GGUF-hermes"
    # Bill's chat models, via local Lemonade's cloud provider. Duplicates,
    # other Hermes adapters and audio models stay out.
    "bill.Huihui-Qwen3.8-27B-abliterated-GGUF-Q6_K"
    # bill's main model, which Hermes uses too (thinks by default; see its
    # entry in my-sd-models' machineLemonadeModels/bill.nix).
    "bill.Qwen4-35B-A3B-dealignai-Q6_K-GGUF"
  ];
  # How the uncensored chat models should write generate_video prompts (the
  # text lives in my-sd-models). The dealignai model is skipped until its
  # settings are saved once in the UI.
  services.open-webui.modelSystemPrompts = lib.genAttrs [
    "bill.Qwen4-35B-A3B-Unbound-Q6_K-GGUF"
    "pool.Qwen4-35B-A3B-Unbound-Q6_K-GGUF"
    "bill.Huihui-Qwen3.8-27B-abliterated-GGUF-Q6_K"
    "bill.Qwen4-35B-A3B-dealignai-Q6_K-GGUF"
    "Inkling-2-Mini-GGUF-uncensored"
  ] (_: builtins.readFile "${inputs.my-sd-models}/prompts/owu-video-generation.txt");
  # Turning a set of images into videos with the video_batch tool.
  services.open-webui.declaredSkills.video-batch = import "${inputs.my-sd-models}/prompts/owu-video-batch-skill.nix";
  # Workspace models (their prompts and settings live in my-sd-models).
  services.open-webui.declaredModels = import "${inputs.my-sd-models}/open-webui/models.nix";
  # The story bibles' keeper: Hermes's planning model on bill, so keeping
  # them loads no extra model.
  services.open-webui.declaredFunctions.story_keeper.valves.keeper_model =
    "bill.${lib.removePrefix "user." billPrimaryLLMs.planning}";
  # Hermes's "hermesFast" role, as Lemonade lists it (no `user.`).
  services.open-webui.defaultChatModel = lib.removePrefix "user." primaryLLMs.hermesFast;

  # Models defined identically in both hosts' my-sd-models catalogs are
  # offered as pool.<id> (hosts/common/optional/services/olla.nix).
  services.olla.lemonadePool.peers = [ "bill" ];
  # No model is served by both hosts since 2026-12-11 (Qwen4 left this one:
  # it can't load beside the pinned Inkling). If one is pooled again, this
  # third of bill's weight (100) has bill take its requests first: this
  # host's GPU keeps only one chat slot free.
  services.olla.backends.barliman.priority = 33;
  # Olla also routes bill's "coding" model for smolcoder, which can't send
  # Lemonade's key (home/tdoggett/barliman.nix). smolcoder speaks the Ollama
  # API and sends the name as Lemonade's Ollama listing tags it,
  # "<name>:latest", which Olla doesn't map back to the bare name by itself.
  # Side effect: it is also offered as pool.<name>.
  services.olla.models = [ billCodingModel ];
  services.olla.extraSettings.model_aliases."${billCodingModel}:latest" = [ billCodingModel ];

  # Lemonade's cloud backend forwards chat only. Audio goes directly to Bill.
  # Both hosts already share this API key; the
  # connection sends it over plaintext HTTP on the LAN.
  sops.templates."lemonade-bill.env" = {
    content = ''
      LEMONADE_BILL_API_KEY=${config.sops.placeholder."homelab/lemonade/api-key"}
    '';
    restartUnits = [ "lemond.service" ];
  };
  # Added to lemonade.nix's lemonade.env (systemd lists concatenate), and to
  # the pool's key from olla.nix.
  systemd.services.lemond.serviceConfig.EnvironmentFile = [
    config.sops.templates."lemonade-bill.env".path
  ];

  # Send alerts on systemd service failures
  services.systemd-failure-alert.additional-services = [
    "open-webui"
  ];

  # Using Rocm instead of Cuda since AMD APU/GPU
  hardware.nvidia-container-toolkit.enable = lib.mkForce false;
  nixpkgs.config.cudaSupport = lib.mkForce false;
  nixpkgs.config.cudnnSupport = lib.mkForce false;
  nixpkgs.config.rocmSupport = true;

  # Let the iGPU borrow most of system RAM. ONLY enable this together with
  # setting the BIOS iGPU memory (UMA frame buffer) to its minimum - see
  # hosts/common/optional/amd-unified-memory.nix for the reasoning.
  hardware.amdUnifiedMemory.gpuMemoryGiB = 52;
  hardware.amdUnifiedMemory.systemMemoryGiB = 62; # 64 GB minus the 0.5 GB BIOS carve-out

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

  # AMD AI stack on Strix Halo: ROCm + Vulkan + XDNA-2 NPU + FLM; lemond
  # routes each model to the backend it was trained/quantised for.
  hardware.amd-npu = {
    enable = true;
    gpuTarget = "gfx1151";
    enableNPU = true; # XDNA-2 NPU: kernel module, XRT, udev, memlock
    enableFastFlowLM = true; # FastFlowLM NPU inference runtime
    enableLemonade = true;
    enableROCm = true;
    enableVulkan = true;
    # No image generation (dropped 2026-12-10): ComfyUI on smeagol does all of
    # it. This host and bill serve text and audio only.
    enableImageGen = false;
    # No vLLM (dropped 2026-12-02): for one user on this box llama.cpp is as
    # fast or faster, takes quantized models (vLLM ran a 4B at FP16, 9 GB),
    # and gets new architectures sooner (Inkling 2 runs on llama.cpp, in no
    # vLLM release). vLLM's edge, batching many concurrent requests, isn't
    # needed here.
    enableVllm = false;

    # No Strata (dropped 2026-12-10). It served Qwen3.8-Flash-Next (88 GB,
    # experts streamed into a ~20 GB GPU cache), which needed most of this
    # box's GPU memory and evicted the build team's llama.cpp models when
    # loaded; nothing used it any more. Strata 0.2.20+ also runs Inkling 2
    # Mini, batching many requests on one copy: worth testing as this host's
    # Inkling server once nix-amd-ai packages it (check LoRA and image input).
    strata.enable = false;

    # Shared Lemonade wiring (LAN listener, catalog, keys) comes from
    # hosts/common/optional/services/lemonade.nix.
    lemonade = {
      settings = {
        # Two: the pinned Inkling (every Hermes profile, Open WebUI's default)
        # and one slot for whatever else is asked for here. A third model
        # beside two 27Bs ran this machine out of memory on 2026-12-04.
        max_loaded_models = 2;
        auto_evict = true;
        auto_evict_threshold_pct = 0.90; # start evicting at 90% VRAM pressure
        cloud_providers = [
          {
            name = "bill";
            base_url = billLemonadeApiBase;
            allow_insecure_http = true;
          }
        ];
      };
    };
  };

  # The Hermes "worker" profile logs in as agent-worker with this key. It is
  # kept out of hosts/common/users/<user>/keys on purpose: every file there
  # becomes a login key for the main user on every host.
  services.agent-worker.dispatcherKeys =
    let
      keyFile = configLib.relativeToRoot "hosts/common/users/${configVars.username}/agent-worker-keys/barliman.pub";
    in
    lib.optional (builtins.pathExists keyFile) (builtins.readFile keyFile);
  # The harness boots changed hosts as throwaway VMs to check them (PLAN.md,
  # Phase 2).
  services.agent-worker.vmTests.enable = true;
  # Homelab hosts the agents may SSH to (each imports agent-target.nix, which
  # sets what the account there can reach), with the key only agent-worker
  # can read. Its public half: hosts/common/users/<user>/agent-worker-keys/homelab-targets.pub.
  services.agent-worker.targets = [
    "bill" # model training (persistent jobs; see hosts/bill)
    "durin"
    "feanor"
    "smeagol"
    "estel"
  ];
  services.agent-worker.targetKeySecret = "homelab/agent-worker/ssh-key";
  # The worker can't download, and a card branch older than main pins a
  # nix-secrets revision the store doesn't have, so `make check-*` failed in
  # it. The Makefile and nix-config-eval-all take the input from this clone
  # instead (hermes-projects-sync keeps it fast-forwarded to origin/main).
  services.agent-worker.sessionVariables.NIX_SECRETS_PATH = "${config.services.hermes-system.projects.root}/nix-secrets";
  # The word list its commit hook checks (public-repo-guard.nix): the worker has its own home.
  services.agent-worker.sessionVariables.NO_IDENTIFYING_VALUES_FORBIDDEN =
    lib.mkIf (configVars.publicRepo ? forbiddenStrings)
      "${config.home-manager.users.${configVars.username}.xdg.configFile."nix-config/forbidden-strings".source
      }";
  # Hermes as the system `hermes` service instead of a user service in my
  # account (PLAN.md, Phase 6). State moved once with
  # `sudo hermes-migrate-to-system` (see the module's header); setting this
  # back to false returns to the user service on ~/.hermes as it was before
  # the move.
  # Read-only YNAB MCP server (stdio): the hermes service reads the token
  # from this path; see home/tdoggett/barliman.nix (mcp_servers.ynab).
  sops.secrets."ynab/hermes-api-key" = {
    owner = "hermes";
    group = "hermes";
    mode = "0400";
  };

  # Candidate models small enough for this host, tried at night. The real Hermes
  # has no model while one runs (this Lemonade also relays bill's), so the board
  # is paused and its running cards finish first. The pause ends by itself if
  # nothing lifts it (it outlasts the wait and the trial); one somebody else set
  # is left alone.
  services.model-trials = {
    extraTasks = inputs.private-ai-sources.assets.modelTrialTasks;
    runMinutes = 240; # 12 tasks, 3 times each, with and without a LoRA
    requesters = [
      config.services.agent-worker.user
      configVars.username
    ];
    exclusiveUnits = [
      "lemond"
      "cbz-summary-batch-magiv"
    ];
    readyCheck = ''
      export PATH="/run/current-system/sw/bin:$PATH"
      hermes-board-pause --active >/dev/null || hermes-board-pause ${
        toString (with config.services.model-trials; waitMinutes + runMinutes + 20)
      }m "model trial" >/dev/null
      [ "$(hermes-cards-running)" = 0 ]
    '';
    afterwards = ''
      export PATH="/run/current-system/sw/bin:$PATH"
      case $(hermes-board-pause status) in *"(model trial)") hermes-board-pause off ;; esac
    '';
    maxModelGiB = 36;
  };

  # The cards' main model is on bill, and its nightly trial stops it.
  services.hermes-trial-hold.host = "bill";

  services.hermes-ai-scout = {
    enable = true;
    watchlist = inputs.private-ai-sources.assets.aiScout.watchlist;
  };

  # Every server; at most maxCards a day between them. The laptop is only in the note.
  services.hermes-failure-reports.cardHosts = [
    "barliman"
    "bill"
    "bombadil"
    "durin"
    "estel"
    "feanor"
    "smeagol"
  ];

  services.hermes-system = {
    enable = true;
    # Main profile reads open-webui/lemond (and any unit) journals for incident triage;
    # see the module's journalAccess option for the trade-off.
    journalAccess = true;
    # Released cards start on their own, one at a time, when the board is idle.
    autoDispatch.enable = true;
    # A blocked card resumes on its own once Tom (or Claude acting for him)
    # answers it with a comment.
    autoDispatch.resumeOnCommentFrom = [
      "tom"
      "claude"
    ];
    # A deploy waits for running cards to finish (30 minutes at most), so it
    # doesn't restart Hermes under them.
    deployHold.enable = true;
    # The cards reach bill's models through this host's lemond. When a deploy
    # restarts it, a card moves to the backup model and stays there until its
    # turn ends, which can take hours (2027-01-01).
    deployHold.units = [
      "hermes-agent.service"
      "lemond.service"
    ];
    # The Index 01 ring profile's own .env (home/tdoggett/common/optional/hermes/profiles/ring.nix)
    profileEnvTemplates.ring = "hermes-ring.env";
    # The Proton inbox profile's .env (home/tdoggett/common/optional/hermes/profiles/mail.nix; only once
    # nix-secrets names its ntfy topic)
    profileEnvTemplates.mail = "hermes-mail.env";
    # github.appId / installationId default to configVars.github.app (nix-secrets).
    # The repos and what Hermes may do with each are listed in nix-secrets
    # (github.hermesRepos), because this repo is public. nix-secrets itself is
    # cloned with a read-only deploy key, not the App (whose installations can
    # write).
    projects.repos =
      lib.mapAttrs
        (name: repo: {
          inherit (repo) access description;
          url =
            if repo.access == "deploy-key" then
              "git@github.com:${configVars.handle}/${name}.git"
            else
              "https://github.com/${configVars.handle}/${name}.git";
        })
        (
          configVars.github.hermesRepos
            or (throw "barliman: nix-secrets has no github.hermesRepos (the repos Hermes works with); update the nix-secrets input")
        );
    # Read-only keys for the private repos: the nix-secrets clone above, and
    # Nix fetching nix-config's private flake inputs (nix-secrets,
    # my-sd-models, private-ai-sources) when the service user evaluates it.
    github.deployKeys = {
      "${configVars.handle}/nix-secrets" = "homelab/hermes/nix-secrets-deploy-key";
      "${configVars.handle}/my-sd-models" = "homelab/hermes/my-sd-models-deploy-key";
      "${configVars.handle}/private-ai-sources" = "homelab/hermes/private-ai-sources-deploy-key";
    };
  };

  # Headless-Chromium checker for the Hermes build team's QA profile
  # (home/tdoggett/common/optional/services/hermes-build-team.nix), whose
  # shell runs as agent-worker. Added to the user's own packages so the
  # module's default tool list is kept.
  users.users.${config.services.agent-worker.user}.packages = [ pkgs.qa-browser ];

  # Bluetooth - Framework Desktop extras (base settings from bluetooth.nix)
  hardware.bluetooth.settings.General.Experimental = true;
  hardware.bluetooth.settings.Policy.AutoEnable = true;

  systemd.sleep.settings.Sleep = {
    AllowSuspend = "no";
    AllowHibernation = "no";
    AllowHybridSleep = "no";
    AllowSuspendThenHibernate = "no";
  };

  # The networking hostname is used in a lot of places, such as secret retrieval!
  networking = {
    hostName = "barliman";
    networkmanager.enable = true;
    # iwd backend caused "Too many open files" failures at early boot, leaving
    # the machine unconnected after a cold start. wpa_supplicant is more
    # reliable here since barliman is a fixed desktop with no power-mgmt needs.
    # networkmanager.wifi.backend = "iwd";
    enableIPv6 = true;
    firewall.enable = true;
    firewall.allowPing = true;
    # Hermes runs as a home-manager user service (home/tdoggett/common/optional/hermes),
    # and home-manager cannot touch the system firewall, so its ports have to
    # be opened here: the gateway's bearer-key API, and the dashboard and the
    # gateway's Webapp that estel's Caddy proxies. (Its webhook listener is
    # loopback-only, behind pebble-index-hermes-relay.)
    firewall.allowedTCPPorts = [
      configVars.networking.ports.tcp.hermes
      configVars.networking.ports.tcp.hermeswebui
      configVars.networking.ports.tcp.hermes-app
    ];
  };

  # Enabling agent-worker group for main user.
  users.users."${configVars.username}".extraGroups = [ "agent-worker" ];

  # barliman has no Ethernet cable, so a dropped Wi-Fi link means it is
  # unreachable. Its MediaTek MT7925 card is known to drop and stay down on
  # Linux; turn off its PCIe power saving and let the watchdog recover it.
  networking.wifiWatchdog = {
    driverModule = "mt7925e";
    disableDriverAspm = true;
    # With no country set, the card keeps trying the router's 6 GHz access
    # points, fails, and resets its firmware (hundreds of times per boot)
    regulatoryDomain = "US";
    # This box serves externally reachable UIs, so recover sooner: two
    # reconnect tries (checks 2 and 3), then reload the driver at check 4
    driverReloadAfter = 4;
  };

  # Stay on 5 GHz. Even with the country set, every connection roamed to
  # 6 GHz and the first login there went unanswered (up to minutes offline).
  # An LLM box doesn't need 6 GHz bandwidth; staying up matters more.
  networking.homeWifi.band = "a";

  # Prevent network disruption during system rebuilds
  systemd.services.NetworkManager.restartIfChanged = false;

  environment.systemPackages = with pkgs; [
    appimage-run
    glibcLocales
    cmake
    libdrm
    gnumake
    nodejs
    p7zip
    samba
    screen
    unrar
    unzip
    neovim
    wget
  ];

  services.openssh.openFirewall = true;
  services.fail2ban.enable = true;

  # Homelab Beszel monitoring - filesystems and GPU auto-detected
  # services.homelab-beszel-agent = { };

  system.stateVersion = "26.05";

  users.users.root.initialHashedPassword = "$y$j9T$kJlllzou9ACSf/q6LFgPi.$A49llCkktVbbfOHVvdjSRnPD27.jg4xSYaLlG5p9t5A";
}
