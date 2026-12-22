#!/usr/bin/env bash

# Checks whether to use color on a given file descriptor, honoring NO_COLOR.
# Callers can check stdout and stderr separately when one is redirected.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

supports_color() {
  local -r descriptor="${1:?missing terminal file descriptor}"

  if [[ ! -t $descriptor || -n ${NO_COLOR:-} || ${TERM:-dumb} == dumb ]]; then
    return 1
  fi

  local color_count
  color_count=$(tput colors 2>/dev/null) || return 1
  if [[ $color_count =~ ^[0-9]+$ ]] && (( 10#$color_count >= 8 )); then
    return 0
  fi
  return 1
}
