#!/usr/bin/env bash

# Parses Make target arguments for 'options.py' and prints the result as JSON.
# On errors, 'options.py' calls this script again for the target's usage text.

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
