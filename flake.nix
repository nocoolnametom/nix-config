{
  description = "Tom Doggett's Nix-Config";

  inputs = {
    #################### Official NixOS and HM Package Sources ####################

    # Each NixOS host is built on ONE of two bases: `nixpkgs` (the stable release) or
    # `nixpkgs-unstable`. Which host uses which is picked in `nixosConfigurations`
    # below (see `hostBases` / `mkNixosHost`). Independently of its base, every host
    # can still reach the other sets through the overlays: pkgs.stable, pkgs.unstable,
    # pkgs.bleeding and pkgs.old.
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11"; # base of the "stable" hosts
    nixpkgs-stable.url = "github:NixOS/nixpkgs/nixos-26.11"; # also see 'stable-packages' overlay at 'overlays/default.nix"
    nixpkgs-unstable.url = "github:NixOS/nixpkgs/nixos-unstable"; # base of the "unstable" hosts; also see 'unstable-packages' overlay at 'overlays/default.nix"
    nixpkgs-master.url = "github:NixOS/nixpkgs/master"; # also see 'bleeding-packages' overlay at 'overlays/default.nix"
    nixpkgs-old.url = "github:NixOS/nixpkgs/nixos-26.05";

    impermanence.url = "github:nix-community/impermanence";

    # Lanzaboote Secure Bootloader for NixOS
    lanzaboote.url = "github:nix-community/lanzaboote/v1.2.0";
    lanzaboote.inputs.nixpkgs.follows = "nixpkgs";

    hardware.url = "github:nixos/nixos-hardware";

    # Home Manager for the stable hosts.
    home-manager.url = "github:nix-community/home-manager/release-26.11";
    home-manager.inputs.nixpkgs.follows = "nixpkgs-stable";
    # Home Manager for the unstable hosts. Master normally tracks nixos-unstable, but
    # after a NixOS branch-off it can lag: as of 2026-11-30 nixos-unstable reports
    # 27.05 while master still reports 26.11, so the unstable hosts print HM's
    # release-mismatch warning until master bumps. Clears on a later flake update.
    home-manager-unstable.url = "github:nix-community/home-manager";
    home-manager-unstable.inputs.nixpkgs.follows = "nixpkgs-unstable";

    nix-darwin.url = "github:nix-darwin/nix-darwin/nix-darwin-26.11";
    nix-darwin.inputs.nixpkgs.follows = "nixpkgs-stable";

    arion.url = "github:hercules-ci/arion";
    arion.inputs.nixpkgs.follows = "nixpkgs";

    # Windows Subsystem for Linux (WSL)
    # Currently not used, but may be in the future
    # nixos-wsl.url = "github:nix-community/NixOS-WSL/main";

    # Android Virtualization Framework (avf)
    # Pinned to the head of upstream PR #45 (nix-community/nixos-avf#45): trunk
    # d0a62c3 plus one deleted line, `boot.initrd.systemd.enable = true;`, which
    # nixos-26.11 rejects now that the scripted initrd is gone. Pinned by commit so
    # the fork cannot change underneath us.
    # TODO: back to "github:nix-community/nixos-avf" once #45 is merged.
    nixos-avf.url = "github:mio-aotearoa/nixos-avf/4c557dc7444eb6b6b16937e9e788cbd20496748a";
    nixos-avf.inputs.nixpkgs.follows = "nixpkgs";

    #################### Utilities ####################

    # Styling for Visual Applications
    # Stylix for the stable hosts.
    stylix.url = "github:nix-community/stylix/release-26.11";
    stylix.inputs.nixpkgs.follows = "nixpkgs";
    # Stylix for the unstable hosts.
    stylix-unstable.url = "github:nix-community/stylix";
    stylix-unstable.inputs.nixpkgs.follows = "nixpkgs-unstable";

    # Manage KDE Settings and Plasma Desktop via Nix
    plasma-manager.url = "github:nix-community/plasma-manager";
    plasma-manager.inputs.nixpkgs.follows = "nixpkgs";
    plasma-manager.inputs.home-manager.follows = "home-manager-unstable";

    # San Francisco Fonts | Apple Fonts
    apple-fonts.url = "github:Lyndeno/apple-fonts.nix";
    apple-fonts.inputs.nixpkgs.follows = "nixpkgs";
    # SF Compact is unused, and Apple changes the file behind its fixed URL often
    # enough to break evaluation fleet-wide (a hash mismatch twice on 2026-12-04).
    # Following "" points the input at this flake, so the .dmg is never fetched;
    # appleFonts.sf-compact must not be used.
    apple-fonts.inputs.sf-compact.follows = "";

    # Secrets management
    sops-nix.url = "github:Mic92/sops-nix";
    sops-nix.inputs.nixpkgs.follows = "nixpkgs";

    # Pre-commit hooks
    pre-commit-hooks.url = "github:cachix/git-hooks.nix";
    pre-commit-hooks.inputs.nixpkgs.follows = "nixpkgs";

    # Helium Browser
    helium.url = "github:FKouhai/helium2nix/main";
    helium.inputs.nixpkgs.follows = "nixpkgs";

    # Orion Linux Browser
    orion.url = "github:dokokitsune/orion-browser-flake";
    orion.inputs.nixpkgs.follows = "nixpkgs";

    # Nixified.AI
    nixified-ai.url = "github:nixified-ai/flake";

    # AMD-focused Lemonade/ROCm/NPU stack for Strix hardware. A fork: the
    # original (noamsto/nix-amd-ai) was archived in December 2026. It has since
    # moved to tomberek/nix-amd-ai and is open again, without new commits as of
    # 2027-01-01; hermes-ai-scout watches both.
    nix-amd-ai.url = "github:eyduh/nix-amd-ai";

    # Gufo inference engine for Strix Halo, pinned to a release. Keeps its own
    # nixpkgs so its binary cache matches (hosts/common/optional/gufo.nix).
    gufo.url = "github:gufo-org/gufo/v0.45.0";

    # Declarative Flatpak management (like homebrew on nix-darwin)
    # "latest" should be the most recent released version
    nix-flatpak.url = "github:gmodena/nix-flatpak/?ref=latest";

    # Jovian SteamOS-like helpers. Jovian only supports nixos-unstable, so any host
    # importing hosts/common/optional/jovian.nix must use the "unstable" base.
    jovian.url = "github:Jovian-Experiments/Jovian-NixOS";
    jovian.inputs.nixpkgs.follows = "nixpkgs-unstable";

    # Hermes Agent (Nous Research): self-hosted personal agent, used through its
    # own NixOS module. Updating will probably always update the lockfile as
    # main moves several times a day. nixpkgs is deliberately NOT followed:
    # the package is built with uv2nix against upstream's own lock, and
    # following ours risks breaking it.
    hermes-agent.url = "github:NousResearch/hermes-agent/v1.1.2";

    # Hermes plugins
    hermes-herald-push.url = "github:Giton22/hermes-herald-push";
    hermes-herald-push.flake = false;
    hermes-plugin-next-prompt.url = "github:soymarketing/hermes-plugin-next-prompt";
    hermes-plugin-next-prompt.flake = false;
    hermes-official-plugins.url = "github:NousResearch/hermes-official-plugins";
    hermes-official-plugins.flake = false;

    # Disposable email list
    disposable-email-domains.url = "github:disposable-email-domains/disposable-email-domains";
    disposable-email-domains.flake = false;

    #################### Personal Repositories ####################
    # My Wordpress Themes and Plugins
    my-wordpress-plugins.url = "github:nocoolnametom/my-wordpress-plugins";
    my-wordpress-plugins.inputs.nixpkgs.follows = "nixpkgs-unstable";

    # My SD models for various machines
    # Authenticate via ssh and use shallow clone (in case I ever put a model in here)
    # my-sd-models.url = "path:/home/tdoggett/Projects/nocoolnametom/my-sd-models"; # For testing
    my-sd-models.url = "git+ssh://git@github.com/nocoolnametom/my-sd-models.git?ref=main&shallow=1";
    my-sd-models.inputs.nixpkgs.follows = "nixpkgs";
    my-sd-models.inputs.nixified-ai.follows = "nixified-ai";
    my-sd-models.inputs.git-hooks.follows = "pre-commit-hooks";

    # comin: GitOps deployer. A host polls this repo's main branch and switches to it.
    # See hosts/common/optional/services/comin.nix and docs/agent-tasks/comin-rollout.md.
    comin.url = "github:nlewo/comin";
    comin.inputs.nixpkgs.follows = "nixpkgs";

    # Private secrets repo
    # Authenticate via ssh and use shallow clone
    nix-secrets.url = "git+ssh://git@github.com/nocoolnametom/nix-secrets.git?ref=main&shallow=1";
    nix-secrets.inputs = { };

    # Private data and homelab-only code that AI agents may change by PR.
    # Secrets and personal details stay in nix-secrets.
    private-ai-sources.url = "git+ssh://git@github.com/nocoolnametom/private-ai-sources.git?ref=main&shallow=1";
    private-ai-sources.inputs.nixpkgs.follows = "nixpkgs";
    private-ai-sources.inputs.git-hooks.follows = "pre-commit-hooks";
  };

  outputs =
    {
      self,
      nixpkgs,
      nixpkgs-unstable,
      impermanence,
      lanzaboote,
      hardware,
      home-manager,
      home-manager-unstable,
      nix-darwin,
      arion,
      stylix,
      plasma-manager,
      apple-fonts,
      sops-nix,
      helium,
      orion,
      nixified-ai,
      nix-flatpak,
      jovian,
      disposable-email-domains,
      my-wordpress-plugins,
      my-sd-models,
      nix-secrets,
      private-ai-sources,
      hermes-herald-push,
      hermes-plugin-next-prompt,
      hermes-official-plugins,
      ...
    }@inputs:
    let
      inherit (self) outputs;
      forAllSystems = nixpkgs.lib.genAttrs [
        "x86_64-linux" # Most other systems
        "aarch64-linux" # Raspberry Pi 4 and Pixel Phones
        "aarch64-darwin" # Apple Silicon
      ];
      inherit (nixpkgs) lib;
      configVars = import ./vars { inherit inputs lib; };
      configLib = import ./lib { inherit lib; };
      configurationRevision = self.rev or self.dirtyRev or null;
      # Hermes version: the single source of truth is the `hermes-agent` input's
      # tag (inputs.hermes-agent.url). Flake inputs don't expose their ref, so
      # read it back from flake.lock ("v0.23.6" -> "0.23.6").
      hermesVersion = lib.removePrefix "v" (
        (builtins.fromJSON (builtins.readFile ./flake.lock)).nodes.hermes-agent.original.ref
      );
      # The two bases a NixOS host can be built on. Each bundles a nixpkgs with the
      # Home Manager and Stylix that match its release, because those projects check
      # (and warn) when their release differs from the system's nixpkgs.
      # Modules receive the chosen bundle as the `hostBase` special arg: use
      # `hostBase.home-manager` / `hostBase.stylix` / `hostBase.nixpkgs` instead of
      # `inputs.home-manager` etc. wherever the version must match the host's base.
      hostBases = {
        stable = {
          name = "stable";
          nixpkgs = inputs.nixpkgs;
          home-manager = inputs.home-manager;
          stylix = inputs.stylix;
        };
        unstable = {
          name = "unstable";
          nixpkgs = inputs.nixpkgs-unstable;
          home-manager = inputs.home-manager-unstable;
          stylix = inputs.stylix-unstable;
        };
      };
      # Default special args: everything that does not pick a base (nix-darwin,
      # the HM-only machines, archived hosts) is on the stable base.
      specialArgs = {
        inherit
          inputs
          outputs
          hermesVersion
          configVars
          configLib
          nixpkgs
          configurationRevision
          ;
        hostBase = hostBases.stable;
      };
      # Build a NixOS host on the given base (hostBases.stable or hostBases.unstable).
      mkNixosHost =
        { base, hostPath }:
        let
          hostSpecialArgs = specialArgs // {
            hostBase = base;
            nixpkgs = base.nixpkgs;
          };
        in
        base.nixpkgs.lib.nixosSystem {
          specialArgs = hostSpecialArgs;
          modules = [
            base.home-manager.nixosModules.home-manager
            { home-manager.extraSpecialArgs = hostSpecialArgs; }
            hostPath
          ];
        };
      # System names for per-system pre-push hooks in checks/.
      # builtins.attrNames is lazy — only forces top-level keys, never the configs themselves.
      # NOTE: NixOS keys are static strings (safe). Darwin key is dynamic but always present.
      # HM config keys are omitted: they use dynamic nix-secrets references whose attrs may
      # not always exist, and would cause `nix develop` to fail if nix-secrets changes.
      nixosNames = builtins.attrNames outputs.nixosConfigurations;
      darwinNames = builtins.attrNames outputs.darwinConfigurations;
    in
    {
      # Custom modules to enable special functionality for nixos or home-manager oriented configs.
      nixosModules = import ./modules/nixos;
      darwinModules = import ./modules/darwin;
      homeModules = import ./modules/home-manager;

      # Custom modifications/overrides to upstream packages.
      overlays = import ./overlays { inherit inputs outputs hermesVersion; };

      # Custom packages to be shared or upstreamed. Only the ones whose
      # meta.platforms include this system: without the filter, `nix flake
      # check` on Linux fails on the darwin-only display-info and yknotify.
      # (The overlay still offers every package; this is only the flake output.)
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        nixpkgs.lib.filterAttrs (
          _name: package:
          nixpkgs.lib.isDerivation package && nixpkgs.lib.meta.availableOn pkgs.stdenv.hostPlatform package
        ) (import ./pkgs { inherit inputs pkgs; })
      );

      checks = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        import ./checks {
          inherit
            inputs
            system
            pkgs
            nixosNames
            darwinNames
            ;
        }
      );

      # Nix formatter available through 'nix fmt' https://github.com/NixOS/nixfmt
      formatter = forAllSystems (system: nixpkgs.legacyPackages.${system}.nixfmt);

      # Shell configured with packages that are typically only needed when working on or with nix-config.
      # Also wires the pre-commit-check shellHook so `nix develop` auto-installs git hooks.
      devShells = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          checksForSystem = import ./checks {
            inherit
              inputs
              system
              pkgs
              nixosNames
              darwinNames
              ;
          };
          # Only provide darwin-rebuild on Darwin systems
          darwin-rebuild =
            if pkgs.lib.hasSuffix "-darwin" system then nix-darwin.packages.${system}.darwin-rebuild else null;
        in
        import ./shell.nix {
          inherit pkgs system darwin-rebuild;
          inherit (checksForSystem) pre-commit-check;
        }
      );

      #################### NixOS Configurations ####################
      #
      # Building configurations available through `nixos-rebuild --flake .#hostname`
      #
      # You can dry-run any machine's config on another machine with the flake already in `/etc/nixos`
      # via `nixos-rebuild dry-build --flake .#hostname`

      # Each host picks its base: hostBases.stable (nixos-26.11) for the always-on
      # servers, hostBases.unstable for the desktops/laptops that want newer software.
      nixosConfigurations = {
        # System76 Pangolin 11 AMD Laptop
        pangolin11 = mkNixosHost {
          base = hostBases.unstable;
          hostPath = ./hosts/pangolin11;
        };
        # Beelink SER5 Mini PC
        estel = mkNixosHost {
          base = hostBases.stable;
          hostPath = ./hosts/estel;
        };
        # Linode 4GB VPS
        bombadil = mkNixosHost {
          base = hostBases.stable;
          hostPath = ./hosts/bombadil;
        };
        # AMD Desktop Dual Boot
        # Unstable on purpose: newer NVIDIA drivers/CUDA for ComfyUI and InvokeAI
        # (image and video generation). Jovian also requires unstable, if VR returns.
        smeagol = mkNixosHost {
          base = hostBases.unstable;
          hostPath = ./hosts/smeagol;
        };
        # AMD Framework Desktop Dual Boot
        barliman = mkNixosHost {
          base = hostBases.unstable;
          hostPath = ./hosts/barliman;
        };
        # Framework Desktop (AI Max+ PRO 495, 192 GB): big-model server + Nix builder
        # Unstable for the same reason as barliman: nix-amd-ai tracks it.
        bill = mkNixosHost {
          base = hostBases.unstable;
          hostPath = ./hosts/bill;
        };
        # KAMRUI E2 Mini PC
        durin = mkNixosHost {
          base = hostBases.stable;
          hostPath = ./hosts/durin;
        };
        # UGREEN DXP4800 Plus NAS (replacing cirdan)
        feanor = mkNixosHost {
          base = hostBases.stable;
          hostPath = ./hosts/feanor;
        };
        # Pixel 10 Fold
        droid = mkNixosHost {
          base = hostBases.stable;
          hostPath = ./hosts/droid;
        };
      };

      #################### Archived NixOS Configurations ####################
      #
      # These systems are no longer in active use but are maintained for reference
      # and to ensure configuration examples remain valid. They are still validated
      # by `nix flake check`.
      #
      # To build an archived system: `nixos-rebuild build --flake .#thinkpadx1`
      #
      archivedNixosConfigurations = {
        # Thinkpad X1 Carbon Laptop (ARCHIVED)
        thinkpadx1 = lib.nixosSystem {
          inherit specialArgs;
          modules = [
            home-manager.nixosModules.home-manager
            { home-manager.extraSpecialArgs = specialArgs; }
            ./hosts/archived/thinkpadx1
          ];
        };
        # Asus Zenbook 13 Laptop (ARCHIVED)
        melian = lib.nixosSystem {
          inherit specialArgs;
          modules = [
            home-manager.nixosModules.home-manager
            { home-manager.extraSpecialArgs = specialArgs; }
            ./hosts/archived/melian
          ];
        };
        # Raspberry Pi 5 (ARCHIVED)
        # Commented out because the nixos-raspberrypi input is currently not used
        # Uncomment the input above and the block below before using it!
        # william = nixos-raspberrypi.lib.nixosSystem {
        #   inherit specialArgs;
        #   modules = [
        #     home-manager.nixosModules.home-manager
        #     { home-manager.extraSpecialArgs = specialArgs; }
        #     ./hosts/archived/william
        #   ];
        # };
        # Windows WSL2 NixOS (ARCHIVED)
        sauron = lib.nixosSystem {
          inherit specialArgs;
          modules = [
            home-manager.nixosModules.home-manager
            { home-manager.extraSpecialArgs = specialArgs; }
            ./hosts/archived/sauron
          ];
        };
        # Linode 4GB VPS (ARCHIVED)
        glorfindel = lib.nixosSystem {
          inherit specialArgs;
          modules = [
            home-manager.nixosModules.home-manager
            { home-manager.extraSpecialArgs = specialArgs; }
            ./hosts/archived/glorfindel
          ];
        };
        # Raspberry Pi 4 (ARCHIVED)
        # Did not use the nixos-raspberrypi input, so not commented out
        bert = lib.nixosSystem {
          inherit specialArgs;
          modules = [
            home-manager.nixosModules.home-manager
            { home-manager.extraSpecialArgs = specialArgs; }
            ./hosts/archived/bert
          ];
        };
        # AWS EC2 Instance (ARCHIVED)
        fedibox = lib.nixosSystem {
          inherit specialArgs;
          modules = [
            home-manager.nixosModules.home-manager
            { home-manager.extraSpecialArgs = specialArgs; }
            ./hosts/archived/fedibox
          ];
        };
      };

      #################### Nix-Darwin Configurations ####################
      #
      # Building configurations available through `darwin-rebuild --flake ~/.config/nix-darwin#hostname`
      #
      darwinConfigurations = {
        # Apple Macbook Pro 16 2003
        "${nix-secrets.networking.work.macbookpro.name}" = nix-darwin.lib.darwinSystem {
          inherit specialArgs;
          modules = [
            home-manager.darwinModules.home-manager
            { home-manager.extraSpecialArgs = specialArgs; }
            ./hosts/work/macbookpro
          ];
        };
      };

      #################### HM-Only Configurations ####################
      #
      # Building configurations available through `home-manager switch --flake ~/.config/home-manager#user@hostname`
      #
      legacyPackages = forAllSystems (system: {
        homeConfigurations = {
          # Steam Deck
          "deck@${nix-secrets.networking.subnets.steamdeck.name}" =
            home-manager.lib.homeManagerConfiguration
              {
                pkgs = specialArgs.nixpkgs.legacyPackages.${system};
                extraSpecialArgs = specialArgs;
                modules = [
                  ./home/tdoggett/steamdeck.nix
                ];
              };
          # Steam Machine
          "deck@${nix-secrets.networking.subnets.steammachine.name}" =
            home-manager.lib.homeManagerConfiguration
              {
                pkgs = specialArgs.nixpkgs.legacyPackages.${system};
                extraSpecialArgs = specialArgs;
                modules = [
                  ./home/tdoggett/steammachine.nix
                ];
              };
        };
      });

      #################### Archived HM-Only Configurations ####################
      #
      # No longer built. Config files preserved in home/tdoggett/archived/ for reference.
      #
      # vm1 — Ubuntu work VM (ARCHIVED): nix-secrets.networking.work.vm1 removed
      #   home/tdoggett/archived/vm1.nix
    };
}
