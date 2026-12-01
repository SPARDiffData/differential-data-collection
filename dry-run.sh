#!/usr/bin/env bash
# Starts a diffdata dry run on macOS or Linux: a fresh start beside whatever is already there.
# For testing only: producers use install.sh. Run in your own Terminal:
#
#   curl -fsSL https://raw.githubusercontent.com/SPARDiffData/differential-data-collection/main/dry-run.sh | bash
#
# It downloads install.sh, renames ~/.diffdata and ~/diffdata-data to <name>-before-<run name>
# if they're there, then runs install.sh with a new code folder, ~/ddc-<run name>. Anything
# after `bash -s --` goes to install.sh, such as the team file's path.
#
# It never deletes, opens or copies anything, and never replaces a file or folder. It stops
# before moving anything if install.sh can't be downloaded, if it runs as root or under sudo,
# or if Claude Code runs it. If a folder can't be moved, it stops before installing.

set -euo pipefail

INSTALL_URL="https://raw.githubusercontent.com/SPARDiffData/differential-data-collection/main/install.sh"

stop() {
  printf 'diffdata dry run: %s\n' "$*" >&2
  exit 1
}
there() { [ -e "$1" ] || [ -L "$1" ]; }

# All in one function, so a download cut short runs nothing.
main() {
  local run installer name
  if [ "$(id -u)" -eq 0 ] || [ -n "${SUDO_USER:-}" ]; then
    stop "Don't run this as root or with sudo. Nothing was changed."
  fi
  if [ -n "${CLAUDECODE+x}" ]; then
    stop "Run this yourself, in your own Terminal, not through Claude. Nothing was changed."
  fi
  case "${HOME:-}" in
    /?*) ;;
    *) stop "Couldn't find your home folder. Nothing was changed." ;;
  esac
  [ -d "$HOME" ] || stop "Couldn't find your home folder. Nothing was changed."
  installer="$(curl -fsSL "$INSTALL_URL")" || installer=""
  [ -n "$installer" ] || stop "Couldn't download the installer. Check your connection, then run the line again. Nothing was changed."

  run="$(date +%m%d-%H%M%S)"
  for name in ".diffdata-before-$run" "diffdata-data-before-$run" "ddc-$run"; do
    if there "$HOME/$name"; then
      stop "~/$name is already there. Wait a second, then run the line again. Nothing was changed."
    fi
  done
  for name in .diffdata diffdata-data; do
    if there "$HOME/$name"; then
      mv -n "$HOME/$name" "$HOME/$name-before-$run" || true
      if there "$HOME/$name"; then
        stop "Couldn't move ~/$name. Close anything using it and get help. Nothing was deleted or installed."
      fi
      printf 'Moved ~/%s to ~/%s-before-%s\n' "$name" "$name" "$run"
    fi
  done
  printf 'RUN-NAME: %s\n' "$run"
  printf 'If the installer stops, fix the problem, then run the dry-run line again, not the install line.\n'
  printf 'Anything already moved keeps its new name.\n'
  DIFFDATA_REPO="$HOME/ddc-$run" bash -c "$installer" install.sh "$@" </dev/null
}

main "$@"
