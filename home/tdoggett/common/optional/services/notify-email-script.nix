# The `notify-email` command, as a function of where its SMTP secrets are, so
# the Home Manager module (notify-email.nix, the user's sops secrets) and the
# system Hermes service (hosts/common/optional/services/hermes-system.nix, the
# system's sops secrets) build the same script.
#
#   smtp: { host, port, username, password, sendingDomain } -> secret file paths
#   to:   the one address it sends to
{
  pkgs,
  lib,
  smtp,
  to,
}:
pkgs.writeShellApplication {
  name = "notify-email";
  runtimeInputs = [
    pkgs.coreutils
    pkgs.msmtp
  ];
  text = ''
    if [ $# -lt 1 ] || [ -z "$1" ]; then
      echo "usage: notify-email <subject> [sender] < body" >&2
      exit 2
    fi
    subject=$(printf '%s' "$1" | tr '\r\n' '  ') # one header line, nothing injected
    sender=''${2:-hermes}
    case $sender in *[!A-Za-z0-9._-]*) echo "notify-email: bad sender name" >&2; exit 2 ;; esac
    to=${lib.escapeShellArg to}
    from="noreply+$sender@$(cat ${smtp.sendingDomain})"
    body=$(cat)
    {
      printf 'From: %s\nTo: %s\nSubject: %s\nDate: %s\nContent-Type: text/plain; charset=utf-8\n\n' \
        "$from" "$to" "$subject" "$(date -R)"
      printf '%s\n' "$body"
    } | msmtp \
      --host="$(cat ${smtp.host})" --port="$(cat ${smtp.port})" \
      --tls=on --tls-starttls=off --auth=on \
      --user="$(cat ${smtp.username})" --passwordeval="cat ${smtp.password}" \
      --from="$from" -- "$to"
    echo "notify-email: sent \"$subject\""
  '';
}
