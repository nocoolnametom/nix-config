{ lib, pkgs, ... }:
{
  programs.tmux = lib.mkMerge [
    {
      enable = false;
    }
    (lib.optionalAttrs (pkgs.stdenv.hostPlatform.isDarwin) {
      enableMouse = true;
      enableSensible = true;
    })
  ];
}
