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

  # Outbound mail guard. Anyone running code as the pool user can skip sendmail_path and speak SMTP
  # themselves, so the limits live outside PHP: the firewall lets the pool user reach only a
  # dedicated Postfix listener, and that listener accepts one sender address, only the site's own
  # users as recipients, and a few messages a minute. Everything else is refused and alerted on.
  # Matters doubly here: Postfix relays through the owner's Gmail account, which spam would get
  # suspended.
  wpPoolUser = config.services.phpfpm.pools."wordpress-${domain}".user;
  mailGuardPort = 10025;
  mailGuardDir = "/var/lib/wordpress-mail-guard";
  mailGuardSender = "wordpress@${domain}";
  mailGuardSenderMap = pkgs.writeText "wordpress-mail-senders" "${mailGuardSender} OK\n";
  # Written by wordpress-mail-guard from the database; root-owned so the pool user can't widen it.
  mailGuardRecipientMap = "${mailGuardDir}/recipients";
  mailGuardSmtpPorts = "25,465,587,2525";

  mailGuardScript = pkgs.writeShellScript "wordpress-mail-guard" ''
    set -euo pipefail
    export PATH=${
      lib.makeBinPath [
        config.services.mysql.package
        pkgs.coreutils
        pkgs.gnugrep
        pkgs.gnused
        pkgs.diffutils
        config.systemd.package
      ]
    }
    problems=""

    # Allowed recipients: the known accounts and the site's admin address. An edit to any of them
    # is reported, since repointing one is how an intruder would get mail out through the guard.
    new=$(mariadb -N -B ${wpDb.name} -e "
      SELECT LOWER(user_email) FROM ${wpDb.tablePrefix}users
        WHERE ID IN (${sqlList knownUserIds}) AND user_email <> '''
      UNION
      SELECT LOWER(option_value) FROM ${wpDb.tablePrefix}options
        WHERE option_name = 'admin_email' AND option_value <> '''" | sort -u | sed 's/$/ OK/')
    if [ -z "$new" ]; then
      echo "No recipient addresses found in the database; keeping the previous list"
      exit 1
    fi
    if [ -f ${mailGuardRecipientMap} ] && [ "$new" != "$(cat ${mailGuardRecipientMap})" ]; then
      problems+="Allowed recipient list changed (a user's or the admin email address was edited):"$'\n'
      problems+="$(diff ${mailGuardRecipientMap} - <<<"$new" || true)"$'\n'
    fi
    install -m 0640 -g ${config.services.postfix.group} /dev/null ${mailGuardRecipientMap}.tmp
    printf '%s\n' "$new" > ${mailGuardRecipientMap}.tmp
    mv ${mailGuardRecipientMap}.tmp ${mailGuardRecipientMap}

    blocked=$(journalctl -q -k --since "-1h" | grep -c "wordpress-smtp-blocked" || true)
    [ "$blocked" != "0" ] && problems+="$blocked direct SMTP connection(s) from the WordPress user were blocked by the firewall"$'\n'
    rejected=$(journalctl -q --since "-1h" SYSLOG_IDENTIFIER=postfix/wordpress/smtpd | grep -E "reject:|rate limit" || true)
    [ -n "$rejected" ] && problems+="Postfix refused WordPress mail:"$'\n'"$rejected"$'\n'

    if [ -n "$problems" ]; then
      echo "Possible mail abuse from ${domain}:"
      echo "$problems"
      exit 1
    fi
    echo "${domain}: no refused or blocked outbound mail in the last hour"
  '';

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
    "wordpress-mail-guard"
  ];

  # The only SMTP service the pool user may reach (see mailGuardScript). Bound to localhost, so any
  # other local user reaching it is held to the same sender and recipient limits.
  services.postfix.settings.master.wordpress_inet = {
    name = "127.0.0.1:${toString mailGuardPort}";
    type = "inet";
    private = false;
    command = "smtpd";
    args = [
      "-o"
      "syslog_name=postfix/wordpress"
      "-o"
      "smtpd_sasl_auth_enable=no"
      "-o"
      "smtpd_tls_security_level=none"
      "-o"
      "smtpd_client_restrictions=permit_mynetworks,reject"
      "-o"
      "smtpd_sender_restrictions=check_sender_access,texthash:${mailGuardSenderMap},reject"
      "-o"
      "smtpd_relay_restrictions=check_recipient_access,texthash:${mailGuardRecipientMap},reject"
      "-o"
      "smtpd_recipient_restrictions=check_recipient_access,texthash:${mailGuardRecipientMap},reject"
      "-o"
      "smtpd_recipient_limit=5"
      # Per minute (anvil_rate_time_unit). Localhost is exempt from rate limits by default.
      "-o"
      "smtpd_client_message_rate_limit=10"
      "-o"
      "smtpd_client_event_limit_exceptions="
    ];
  };

  systemd.services.wordpress-mail-guard = {
    description = "Refresh ${domain}'s mail recipient list and check for refused outbound mail";
    after = [ "mysql.service" ];
    requires = [ "mysql.service" ];
    # Also at boot, so the recipient list exists before WordPress first sends mail.
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      StateDirectory = "wordpress-mail-guard";
      ExecStart = mailGuardScript;
    };
  };
  systemd.timers.wordpress-mail-guard = {
    wantedBy = [ "timers.target" ];
    timerConfig.OnCalendar = "hourly";
  };

  # Own chain, so a firewall reload replaces the rules instead of stacking copies; ip46tables is
  # defined by the NixOS firewall script. LOG lines are what wordpress-mail-guard alerts on.
  assertions = [
    {
      assertion = config.networking.firewall.enable && !config.networking.nftables.enable;
      message = "The WordPress mail guard uses iptables rules; it needs networking.firewall with the iptables backend.";
    }
  ];
  networking.firewall.extraCommands = ''
    ip46tables -N wordpress-smtp-out 2>/dev/null || ip46tables -F wordpress-smtp-out
    iptables -A wordpress-smtp-out -d 127.0.0.1 -p tcp --dport ${toString mailGuardPort} -j RETURN
    ip46tables -A wordpress-smtp-out -p tcp -m multiport --dports ${mailGuardSmtpPorts},${toString mailGuardPort} \
      -m limit --limit 10/min -j LOG --log-prefix "wordpress-smtp-blocked: " --log-uid
    ip46tables -A wordpress-smtp-out -p tcp -m multiport --dports ${mailGuardSmtpPorts},${toString mailGuardPort} -j REJECT
    ip46tables -D OUTPUT -p tcp -m owner --uid-owner ${wpPoolUser} -j wordpress-smtp-out 2>/dev/null || true
    ip46tables -I OUTPUT -p tcp -m owner --uid-owner ${wpPoolUser} -j wordpress-smtp-out
  '';
  networking.firewall.extraStopCommands = ''
    ip46tables -D OUTPUT -p tcp -m owner --uid-owner ${wpPoolUser} -j wordpress-smtp-out 2>/dev/null || true
    ip46tables -F wordpress-smtp-out 2>/dev/null || true
    ip46tables -X wordpress-smtp-out 2>/dev/null || true
  '';
  services.nginx.virtualHosts."www.${inputs.nix-secrets.networking.blog.friends.domain}" = {
    forceSSL = true;
    enableACME = true;
    globalRedirect = inputs.nix-secrets.networking.blog.friends.domain;
  };
  services.phpfpm.pools."wordpress-${domain}" = {
    # Attribute-set form; the plain-string form is deprecated in nixpkgs.
    phpOptions = {
      extension = "${pkgs.phpExtensions.imagick}/lib/php/extensions/imagick.so";
      # nixpkgs runs PHP-FPM pools with NoNewPrivileges/RestrictSUIDSGID, so the setgid postdrop
      # behind Postfix's sendmail can't write to the queue: it retries forever and holds the worker.
      # Each spam comment's moderation email cost one worker until the pool ran out and the site hung.
      # Hand mail to the local Postfix over SMTP instead (localhost is in its mynetworks), which needs
      # no privileges, so the hardening stays on for a site that has been taken over before.
      # Goes to the guarded listener below (mailGuardPort), the only SMTP port the pool user can reach.
      sendmail_path = ''"${pkgs.msmtp}/bin/msmtp --host=127.0.0.1 --port=${toString mailGuardPort} --tls=off --auth=off --timeout=30 --from=${mailGuardSender} -t"'';
    };
    # Safety net: a request that hangs for any other reason is killed, not left holding a worker.
    settings."request_terminate_timeout" = "120s";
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
        # Local honeypot/heuristic comment filter; catches what Akismet lets through to moderation.
        antispam-bee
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
