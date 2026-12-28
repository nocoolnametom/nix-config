# Cursor settings for the Linux GUI hosts (pangolin11, smeagol). Kept out of
# hosts/common/optional/stylix.nix because `stylix.cursor` does not exist in
# Stylix's Darwin module set (darwin/default.nix does not import cursor.nix),
# and the shared file is imported by the work Mac too. Import this file only
# on Linux hosts; Stylix's NixOS cursor module only sets XCURSOR_SIZE.
# With Home Manager Stylix disabled, phinger-cursors is not installed or selected;
# Plasma keeps its separately configured breeze_cursors theme.
{ pkgs, lib, ... }:
{
  stylix.cursor.package = lib.mkDefault pkgs.phinger-cursors;
  stylix.cursor.name = lib.mkDefault "phinger-cursors-light";
  stylix.cursor.size = lib.mkDefault 24;
}
