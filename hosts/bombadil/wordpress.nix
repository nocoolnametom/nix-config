{
  inputs,
  pkgs,
  lib,
  config,
  configVars,
  ...
}:
let
  # WordPress comes from nixpkgs master so security releases land a day or more before they
  # reach nixos-unstable: the 2026-07 wp2shell fix merged to master ~37h before this site was
  # exploited, while unstable was still on the vulnerable release. This only helps because the
  # daily auto-upgrade refreshes nixpkgs-master (extraUpdateInputs below); without that, master
  # would stay pinned at the committed flake.lock and be slower than unstable, not faster.
  wpPkgBase = pkgs.bleeding;
  wpPkg = wpPkgBase.wordpress;
  wpPluginPkgs = wpPkgBase.wordpressPackages;

  domain = inputs.nix-secrets.networking.blog.friends.domain;
  wpDb = config.services.wordpress.sites.${domain}.database;

  # Account IDs that are allowed to exist, and the subset allowed to be administrators. Registration
  # is closed and the site has been dormant since 2019, so any other account, any change to the
  # admin set, or any new/edited content means someone is in who shouldn't be. Update these lists
  # when the site's owners deliberately add a user or start posting again.
  knownUserIds = [
    1
    2
    3
    4
    5
    6
  ];
  knownAdminIds = [
    1
    3
    5
  ];
  sqlList = ids: lib.concatMapStringsSep "," toString ids;

  # Fails (and so fires systemd-failure-alert) on any sign of a takeover like the 2026-07 wp2shell
  # one, where rogue administrators sat unnoticed for months after core was already patched.
  auditScript = pkgs.writeShellScript "wordpress-audit" ''
    set -euo pipefail
    q() { ${config.services.mysql.package}/bin/mariadb -N -B -u ${wpDb.user} ${wpDb.name} -e "$1"; }
    problems=""

    unknownUsers=$(q "SELECT GROUP_CONCAT(CONCAT(ID,':',user_login,' <',user_email,'>') SEPARATOR ', ') FROM ${wpDb.tablePrefix}users WHERE ID NOT IN (${sqlList knownUserIds})")
    [ "$unknownUsers" != "NULL" ] && problems+="Unknown accounts: $unknownUsers"$'\n'

    admins=$(q "SELECT GROUP_CONCAT(user_id ORDER BY user_id) FROM ${wpDb.tablePrefix}usermeta WHERE meta_key='${wpDb.tablePrefix}capabilities' AND meta_value LIKE '%administrator%'")
    [ "$admins" != "${sqlList knownAdminIds}" ] && problems+="Administrator set is [$admins], expected [${sqlList knownAdminIds}]"$'\n'

    appPasswords=$(q "SELECT COUNT(*) FROM ${wpDb.tablePrefix}usermeta WHERE meta_key='_application_passwords'")
    [ "$appPasswords" != "0" ] && problems+="$appPasswords account(s) have application passwords"$'\n'

    changed=$(q "SELECT GROUP_CONCAT(CONCAT(ID,' ',post_type,' by user ',post_author) SEPARATOR ', ') FROM ${wpDb.tablePrefix}posts WHERE post_modified_gmt > UTC_TIMESTAMP() - INTERVAL 2 HOUR AND post_type NOT IN ('oembed_cache','auto-draft')")
    [ "$changed" != "NULL" ] && problems+="Content changed in the last 2 hours: $changed"$'\n'

    if [ -n "$problems" ]; then
      echo "Possible compromise of ${domain}:"
      echo "$problems"
      exit 1
    fi
    echo "${domain}: users, administrators and content unchanged"
  '';
in
{
  # Testing WP Install
  services.wordpress.webserver = "nginx";
  services.nginx.virtualHosts."${domain}" = {
    forceSSL = true;
    enableACME = true;
    # Neither endpoint is used by this site. The REST batch route was the entry point of the
    # wp2shell chain (CVE-2026-63030); XML-RPC is a common password-guessing target.
    locations."= /xmlrpc.php".return = "403";
    locations."^~ /wp-json/batch/".return = "403";
    extraConfig = ''
      if ($arg_rest_route ~* "^(/|%2f)batch") { return 403; }
    '';
  };

  systemd.services.wordpress-audit = {
    description = "Check ${domain} for unknown accounts and unexpected changes";
    after = [ "mysql.service" ];
    requires = [ "mysql.service" ];
    serviceConfig = {
      Type = "oneshot";
      User = wpDb.user;
      ExecStart = auditScript;
    };
  };
  systemd.timers.wordpress-audit = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "hourly";
      Persistent = true;
    };
  };

  services.systemd-failure-alert.additional-services = [
    "wordpress-audit"
    "mysql-backup"
  ];
  services.nginx.virtualHosts."www.${inputs.nix-secrets.networking.blog.friends.domain}" = {
    forceSSL = true;
    enableACME = true;
    globalRedirect = inputs.nix-secrets.networking.blog.friends.domain;
  };
  services.phpfpm.pools."wordpress-${inputs.nix-secrets.networking.blog.friends.domain}".phpOptions =
    {
      # Attribute-set form; the plain-string form is deprecated in nixpkgs.
      extension = "${pkgs.phpExtensions.imagick}/lib/php/extensions/imagick.so";
    };
  services.mysqlBackup = {
    enable = true;
    databases = [
      configVars.networking.blog.friends.name
    ];
    # Daily. The module itself keeps only one file per database, overwritten each run, so the
    # postStart below adds dated copies; without them a daily run would just shorten the history.
    # Locking (the module default) rather than singleTransaction: some tables are MyISAM.
    calendar = "*-*-* 01:15:00";
  };
  systemd.services.mysql-backup.postStart =
    let
      loc = config.services.mysqlBackup.location;
      retentionDays = 60;
    in
    ''
      stamp=$(date +%F)
      ${lib.concatMapStringsSep "\n" (
        db: ''cp "${loc}/${db}.gz" "${loc}/${db}-$stamp.gz"''
      ) config.services.mysqlBackup.databases}
      # Only touches the dated copies made above; anything else in ${loc} is left alone.
      find "${loc}" -maxdepth 1 -name '*-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9].gz' \
        -mtime +${toString retentionDays} -delete
    '';
  services.wordpress.sites."${inputs.nix-secrets.networking.blog.friends.domain}" = {
    database = {
      name = configVars.networking.blog.friends.name;
    };
    themes = {
      twentyten = pkgs.myWpPlugins.wp-theme-twentyten-ken;
    };
    plugins = {
      inherit (wpPluginPkgs.plugins)
        akismet
        # disable-xml-rpc
        # jetpack
        # merge-minify-refresh
        # simple-login-captcha
        # wordpress-seo
        ;
      inherit (pkgs.myWpPlugins)
        classic-editor
        column-shortcodes
        # simple-csv-tables # Breaks for some reason - can't find a file that should be part of the plugin
        youtube-embed-plus
        wpdatatables
        ;
    };
    settings = {
      FORCE_SSL_ADMIN = true;
      # Code is read-only in the Nix store anyway; this also removes the plugin/theme upload and
      # file-editor screens, which attackers used to drop webshell zips into uploads/.
      DISALLOW_FILE_MODS = true;
      DISALLOW_FILE_EDIT = true;
    };
    # Uncomment this to enable PHP logging debug messages to a debug.log file
    # extraConfig = ''
    #   ini_set( 'error_log', '/var/lib/wordpress/${inputs.nix-secrets.networking.blog.friends.domain}/debug.log' );
    # '';
    # The following writes errors DIRECTLY to the browser, only use as a last resort
    # extraConfig = ''
    #   ini_set( 'display_errors', 1 );
    #   ini_set( 'display_startup_errors', 1 );
    # '';
    extraConfig = ''
      $_SERVER['HTTPS'] = 'on';
    '';
    package = wpPkg.overrideAttrs (oldAttrs: rec {
      installPhase =
        oldAttrs.installPhase
        # These folders link writable on-disk storage to the WP Nix Store package so that WP can write to them
        # Make sure the folders have write access for the wordpress user as made by the systemd rules below
        + ''
          ln -s /var/lib/wordpress/${inputs.nix-secrets.networking.blog.friends.domain}/mmr          $out/share/wordpress/wp-content/mmr
          ln -s /var/lib/wordpress/${inputs.nix-secrets.networking.blog.friends.domain}/wpdatatables $out/share/wordpress/wp-content/wpdatatables
        '';
    });
  };
  systemd.tmpfiles.rules = [
    "d '/var/lib/wordpress/${inputs.nix-secrets.networking.blog.friends.domain}/mmr' 0750 wordpress nginx - -"
    "d '/var/lib/wordpress/${inputs.nix-secrets.networking.blog.friends.domain}/wpdatatables' 0750 wordpress nginx - -"
  ];
}
