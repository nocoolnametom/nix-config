# Welcome hint for logins on a virtual terminal (Ctrl+Alt+F2 and friends).
#
# A common reason to land on a VT on a desktop machine is a lock screen that
# stopped accepting the password; this reminds how to unlock from here.
# Shown only on /dev/ttyN login shells: never over SSH, never in a terminal
# emulator inside the desktop (those are /dev/pts and not login shells).
{ ... }:
{
  programs.bash.profileExtra = ''
    if [[ -z "$SSH_CONNECTION" && -z "$SSH_CLIENT" && "$(tty)" == /dev/tty[0-9]* ]]; then
      printf '\n%s\n%s\n%s\n\n' \
        "Lock screen not taking your password?" \
        "  loginctl unlock-sessions     unlock all of your sessions" \
        "  then Ctrl+Alt+F1 (or whichever VT the desktop is on) to return"
    fi
  '';
}
