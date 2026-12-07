# Mints a GitHub App installation token (valid one hour): a JWT signed with the
# App's private key, exchanged for a token for one installation.
#
#   github-app-token --app-id ID --installation-id ID --key-file PEM [MODE]
#
# MODE `print` (the default) prints the token. `get` makes it a git credential
# helper for https://github.com (git appends the action itself, so configure
# `credential."https://github.com".helper` as the command with its options);
# `store` and `erase` do nothing.
{
  writeShellApplication,
  coreutils,
  curl,
  jq,
  openssl,
}:
writeShellApplication {
  name = "github-app-token";
  runtimeInputs = [
    coreutils
    curl
    jq
    openssl
  ];
  text = ''
    usage() {
      echo "usage: github-app-token --app-id ID --installation-id ID --key-file PEM [print|get|store|erase]" >&2
      exit 2
    }
    app_id="" installation="" key="" mode=print
    while [ $# -gt 0 ]; do
      case $1 in
        --app-id) app_id=''${2:-}; shift 2 ;;
        --installation-id) installation=''${2:-}; shift 2 ;;
        --key-file) key=''${2:-}; shift 2 ;;
        print | get | store | erase) mode=$1; shift ;;
        *) usage ;;
      esac
    done
    [ -n "$app_id" ] && [ -n "$installation" ] && [ -n "$key" ] || usage

    case $mode in
      store | erase) exit 0 ;;
      get)
        host=""
        while IFS='=' read -r k v; do
          [ -z "$k" ] && break
          [ "$k" = host ] && host=$v
        done
        [ "$host" = github.com ] || exit 0
        ;;
    esac

    b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }
    now=$(date +%s)
    header=$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)
    payload=$(printf '{"iat":%d,"exp":%d,"iss":"%s"}' "$((now - 60))" "$((now + 540))" "$app_id" | b64url)
    sig=$(printf '%s.%s' "$header" "$payload" | openssl dgst -sha256 -sign "$key" -binary | b64url)

    token=$(curl -fsS -X POST \
      -H "Authorization: Bearer $header.$payload.$sig" \
      -H "Accept: application/vnd.github+json" \
      -H "X-GitHub-Api-Version: 2022-11-28" \
      "https://api.github.com/app/installations/$installation/access_tokens" | jq -r .token)
    if [ -z "$token" ] || [ "$token" = null ]; then
      echo "github-app-token: no token for installation $installation" >&2
      exit 1
    fi

    if [ "$mode" = get ]; then
      printf 'username=x-access-token\npassword=%s\n' "$token"
    else
      printf '%s\n' "$token"
    fi
  '';
}
