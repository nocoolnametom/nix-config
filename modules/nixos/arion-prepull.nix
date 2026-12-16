{
  config,
  lib,
  pkgs,
  ...
}:

let
  cfg = config.services.arion-prepull;

  prepullScript =
    projectCfg:
    pkgs.writeShellApplication {
      name = "arion-prepull";
      runtimeInputs = [
        projectCfg.dockerPackage
        pkgs.coreutils
        pkgs.gnused
        pkgs.systemd
      ];
      text = builtins.readFile ./arion-prepull.sh;
    };
in
{
  options.services.arion-prepull = {
    projects = lib.mkOption {
      default = { };
      description = ''
        Arion projects whose images are pulled before their container is
        replaced.

        Normally a configuration change restarts `arion-<project>.service`
        straight away, and `arion up` then pulls any image it lacks while the
        service is down - minutes for a large image. For each project listed
        here, a configuration change instead *reloads* the unit, which starts
        `arion-<project>-prepull.service`: it pulls the images while the old
        container keeps serving, then restarts the arion unit onto the new
        configuration. `systemctl reload arion-<project>` does the same by
        hand.
      '';
      example = lib.literalExpression ''
        {
          podfetch = { };
          invokeai.images = [ "ghcr.io/invoke-ai/invokeai:v7.0.0-cuda" ];
        }
      '';
      type = lib.types.attrsOf (
        lib.types.submodule (
          { name, ... }:
          {
            options = {
              images = lib.mkOption {
                type = lib.types.listOf lib.types.str;
                default = lib.unique (
                  lib.concatMap (s: lib.optional ((s.image or null) != null && (s.build or null) == null) s.image) (
                    lib.attrValues
                      config.virtualisation.arion.projects.${name}.settings.out.dockerComposeYamlAttrs.services
                  )
                );
                defaultText = lib.literalMD "every image the project's services pull (those without `build`)";
                description = ''
                  Images to pull, exactly as the project's services name them.
                  Images the project builds itself cannot be pulled.
                '';
              };

              dockerPackage = lib.mkOption {
                type = lib.types.package;
                default = config.virtualisation.docker.package;
                defaultText = lib.literalExpression "config.virtualisation.docker.package";
                description = "Docker package providing the CLI used to pull.";
              };
            };
          }
        )
      );
    };
  };

  config = lib.mkIf (cfg.projects != { }) {
    assertions = lib.mapAttrsToList (project: projectCfg: {
      assertion = projectCfg.images != [ ];
      message = "services.arion-prepull.projects.${project}: no images to pull (does the project build all of its images?)";
    }) cfg.projects;

    systemd.services = lib.mkMerge (
      lib.mapAttrsToList (project: projectCfg: {
        "arion-${project}" = {
          reloadIfChanged = true;
          reload = "${pkgs.systemd}/bin/systemctl start --no-block arion-${project}-prepull.service";
        };

        "arion-${project}-prepull" = {
          description = "Pull images for arion project ${project}, then swap its container";
          after = [
            "docker.service"
            "network-online.target"
          ];
          wants = [ "network-online.target" ];
          requires = [ "docker.service" ];
          serviceConfig = {
            Type = "oneshot";
            ExecStart =
              lib.escapeShellArgs [
                (lib.getExe (prepullScript projectCfg))
                "arion-${project}.service"
                "${config.virtualisation.arion.projects.${project}.settings.out.dockerComposeYaml}"
              ]
              + " "
              + lib.escapeShellArgs projectCfg.images;
          };
        };
      }) cfg.projects
    );
  };
}
