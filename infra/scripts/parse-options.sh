#!/usr/bin/env bash

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

source "$(dirname -- "${BASH_SOURCE[0]}")/lib/options.sh"

readonly operation="${1:?missing options operation}"
shift
case "$operation" in
  parse) parse_options "$@" ;;
  usage) option_usage "$@" ;;
  *) option_error "unknown options operation: $operation" ;;
esac
