# You can build these directly using 'nix build .#example'

{
  pkgs ? import <nixpkgs> { },
  inputs,
  ...
}:

rec {

  #################### Packages with external source ############################
  # These need to all be direct derivations for `nix flake check` to work!

  beszel-agent-bin = pkgs.callPackage ./beszel-agent-bin { };
  comfyui-rocm = pkgs.callPackage ./comfyui-rocm { };
  comfyui-video-api = pkgs.callPackage ./comfyui-video-api { };
  display-info = pkgs.callPackage ./display-info { };
  failure-report = pkgs.callPackage ./failure-report { };
  split-my-cbz = pkgs.callPackage ./split-my-cbz { };
  stash-vr = pkgs.callPackage ./stash-vr { };
  stashapp = pkgs.callPackage ./stashapp { };
  stashapp-tools = pkgs.callPackage ./stashapp-tools { };
  update-cbz-tags = pkgs.callPackage ./update-cbz-tags { };
  normalize-cbz-tags = pkgs.callPackage ./normalize-cbz-tags { };
  cbz-summary-batch = pkgs.callPackage ./cbz-summary-batch { };
  mormoncanon = pkgs.callPackage ./mormoncanon { };
  mormonquotes = pkgs.callPackage ./mormonquotes { };
  managed-config-merge = pkgs.callPackage ./managed-config-merge { };
  github-app-token = pkgs.callPackage ./github-app-token { };
  my-immurok = pkgs.callPackage ./my-immurok { };
  n8n-oidc = pkgs.callPackage ./n8n-oidc { };
  pebble-index-hermes-relay = pkgs.callPackage ./pebble-index-hermes-relay { };
  olla = pkgs.callPackage ./olla { };
  journalofdiscourses = pkgs.callPackage ./journalofdiscourses { };
  image-prompt-loop = pkgs.callPackage ./image-prompt-loop { };
  manga-photo = pkgs.callPackage ./manga-photo { };
  build-cbz-summary = pkgs.callPackage ./build-cbz-summary { };
  amazon-orders-mcp = pkgs.callPackage ./amazon-orders-mcp { };
  image-cleanup = pkgs.callPackage ./image-cleanup { };
  hermes-pr-watch = pkgs.callPackage ./hermes-pr-watch { };
  model-trial = pkgs.callPackage ./model-trial { };
  proton-mail-mcp = pkgs.callPackage ./proton-mail-mcp { };
  ynab-mcp-server = pkgs.callPackage ./ynab-mcp-server { };
  proton-wg-confgen = pkgs.callPackage ./proton-wg-confgen { };
  qa-browser = pkgs.callPackage ./qa-browser { };
  smolcoder = pkgs.callPackage ./smolcoder { };
  slk = pkgs.callPackage ./slk { };
  slack-watch = pkgs.callPackage ./slack-watch { };
  second-brain = pkgs.callPackage ./second-brain { };
  wakatime-zsh-plugin = pkgs.callPackage ./wakatime-zsh-plugin { };
  journal-evidence = pkgs.callPackage ./journal-evidence { };
  whisparr-eros = pkgs.callPackage ./whisparr-eros { };
  yknotify = pkgs.callPackage ./yknotify { };
  # Board check script delivered by kanban cards (t_4c75878c + t_ebef1f5a);
  # provenance noted in pkgs/worktree-integrity/default.nix.
  worktree-integrity = pkgs.callPackage ./worktree-integrity { };

  # UGREEN NASync LED userspace daemons (diskiomon, netdevmon, probe-leds).
  # Linux-only (sysfs LED class and ATA ioctls); no meta.platforms restriction
  # is set so it evaluates on all systems — it will be sent to the Linux remote
  # builder when invoked from macOS.
  # The companion kernel module (led-ugreen) lives in pkgs/ugreen-leds-kmod/
  # and must be called via boot.kernelPackages.callPackage from a NixOS module
  # because it requires a specific kernel version — it cannot be a flat package.
  ugreen-leds-utils = pkgs.callPackage ./ugreen-leds-utils { };

}
