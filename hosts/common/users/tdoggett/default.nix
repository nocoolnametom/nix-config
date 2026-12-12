{
  pkgs,
  config,
  lib,
  configLib,
  configVars,
  inputs,
  ...
}:
let
  # Allows us to reference groups that may not exist on the system
  ifTheyExist = groups: builtins.filter (group: builtins.hasAttr group config.users.groups) groups;
  # Loads all public key files into a list without having to reference them directly
  pubKeys = lib.filesystem.listFilesRecursive (./keys);
  machineName = if config.networking.hostName != "" then config.networking.hostName else "nixos";
in
{
  # User-level persistence is loaded in the `home/<username>/persistence/<hostName>.nix` file!

  # Here is where the Home Manager magic happens!
  home-manager.users.${configVars.username} = import (
    configLib.relativeToRoot "home/${configVars.username}/${machineName}.nix"
  );

  # When gpg-agent serves SSH (home/.../services/gpg-agent.nix), keep gcr's ssh-agent
  # from competing for SSH_AUTH_SOCK. Done here rather than by masking the user unit
  # from Home Manager, which broke HM activation on boot (see that file).
  services.gnome.gcr-ssh-agent.enable =
    lib.mkIf config.home-manager.users.${configVars.username}.services.gpg-agent.enableSshSupport
      false;

  # Allow user to login via SSH
  services.openssh.settings.AllowUsers = [
    config.users.users.${configVars.username}.name
  ];

  users.mutableUsers = lib.mkDefault false;

  # Ensure shared media group exists
  users.groups.media = { };

  # Ensure datadat user and group exists
  users.groups.datadat.gid = 976;
  users.users.datadat = {
    uid = 979;
    isSystemUser = true;
    group = config.users.groups.datadat.name;
    extraGroups = [ "video" ];
    home = "/var/lib/datadat";
  };

  # Lingering starts the user manager at boot, racing Home Manager's activation. On
  # hosts with an ephemeral home the user unit links don't exist yet when the user
  # manager queues default.target, so units like sops-nix.service were only started
  # by HM's own (fragile) unit switch. Activate HM first; it then finds no user
  # manager, skips its unit switch, and the user manager starts with every link in place.
  systemd.services."home-manager-${configVars.username}".before = [
    "user@${toString configVars.uid}.service"
  ];

  users.users.${configVars.username} = {
    isNormalUser = true;
    uid = configVars.uid; # Already 1000 on every host; pinned so the ordering above can name user@<uid>
    # I never could get the sops secret version of this to work with a hashedPasswordFile
    hashedPassword = lib.mkDefault "$y$j9T$5SGpsUDjjH9wZ61QMwXf0.$C.cQnNS.mmXLEQ34/cqfpU.LXJ0BydbEFr4oukpn8u/";
    openssh.authorizedKeys.keys = lib.lists.forEach pubKeys (key: builtins.readFile key);
    extraGroups = [
      "wheel"
    ]
    ++ ifTheyExist [
      "users"
      "input" # input devices
      "audio" # audio levels
      "disk" # mount stuff
      "networkmanager" # connect to network
      "docker" # docker
      "kvm" # virtualization
      "adbusers" # android debugging
      "media" # media downloading
      "video" # monitor
      "dialout" # serial ports for arduino
      "datadat" # stash data managment
    ];

    # Enable systemd user manager linger so services continue running after logout
    # Required for hermes-agent service running under home-manager
    linger = true;
  };
}
