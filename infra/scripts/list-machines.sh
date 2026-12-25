#!/usr/bin/env bash

# Lists Linux EC2 instance types in the AWS profile's region, cheapest Spot price first.
# Shows On-Demand prices alongside 30-day Spot interruption rates.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

usage() {
  local cyan='' reset=''
  if [[ $MACHINES_COLOR == true ]]; then
    cyan=$'\033[1;36m'
    reset=$'\033[0m'
  fi
  cat <<USAGE
${cyan}infra/scripts/list-machines.sh${reset} [options]
${cyan}make list-machines${reset} ARGS='[options]'

Compare Linux EC2 instance types in the AWS profile's region, cheapest Spot price first.
Interrupted shows the share of Linux Spot Instances of each type that AWS interrupted
in that region over the last 30 days. A dash means no data.

  ${cyan}-g, --min-gen N${reset}          Minimum EC2 generation (7 includes c7g, m7i, c8a, ...)
  ${cyan}-G, --max-gen N${reset}          Maximum EC2 generation, inclusive
  ${cyan}-c, --min-cpu N${reset}          Minimum number of vCPUs, inclusive
  ${cyan}-C, --max-cpu N${reset}          Maximum number of vCPUs, inclusive
  ${cyan}-f, --family PREFIXES${reset}    Comma-separated family prefixes, e.g. c,m or c7g,m8g
                           Linux series: a, c, d, dl, f, g, gr, h, hpc, i, im,
                                         inf, is, m, p, r, t, trn, u, vt, x, z
  ${cyan}-a, --arch ARCH${reset}          arm64 or x86_64
  ${cyan}-b, --bare-metal${reset}         Only bare-metal instances
  ${cyan}-p, --pmu${reset}                Only instances with full CPU performance counters
  ${cyan}-P, --no-pager${reset}           Print directly to the terminal
  ${cyan}-h, --help${reset}               Show this help

NO_COLOR=1 disables terminal colors.

Example: ${cyan}./infra/scripts/list-machines.sh --min-gen 7 --family c,m --pmu${reset}
USAGE
  return 0
}

fatal() {
  local -r message="${1:?missing error message}"
  local red='' cyan='' reset=''
  if [[ -t 2 && $MACHINES_COLOR == true ]]; then
    red=$'\033[1;31m'
    cyan=$'\033[1;36m'
    reset=$'\033[0m'
  fi
  printf 'infra/scripts/list-machines.sh: %s%s%s\n' "$red" "$message" "$reset" >&2
  printf '%s./infra/scripts/list-machines.sh --help%s shows the available options.\n' "${cyan:-\`}" "${reset:-\`}" >&2
  exit 2
}

terminal_background() {
  local -r colorfgbg="${COLORFGBG:-}"
  case "${colorfgbg##*;}" in
    0|8) printf 'dark'; return 0 ;;
    7|15) printf 'light'; return 0 ;;
  esac

  if [[ ! -t 0 || ! -t 2 ]] || read -r -t 0; then
    return 0
  fi

  local reply=''
  IFS= read -rs -t 0.1 -d $'\a' -p $'\e]11;?\a' reply || true
  local -r channel='([[:xdigit:]]{2})[[:xdigit:]]{0,2}'
  local -r pattern=$'^\e]11;rgb:'"${channel}/${channel}/${channel}"
  if [[ $reply =~ $pattern ]]; then
    local -r red=$((16#${BASH_REMATCH[1]}))
    local -r green=$((16#${BASH_REMATCH[2]}))
    local -r blue=$((16#${BASH_REMATCH[3]}))
    if (( 299 * red + 587 * green + 114 * blue >= 128000 )); then
      printf 'light'
    else
      printf 'dark'
    fi
  fi
  return 0
}

export MACHINES_MIN_GEN='' MACHINES_MAX_GEN='' MACHINES_MIN_CPU='' MACHINES_MAX_CPU=''
export MACHINES_FAMILY='' MACHINES_ARCH=''
export MACHINES_BARE_METAL=false MACHINES_PMU=false
use_pager=true
truecolor=false
export MACHINES_COLOR=false MACHINES_BACKGROUND=''
if [[ -t 1 && ${TERM:-dumb} != dumb && -z ${NO_COLOR:-} ]]; then
  colors=$(tput colors 2>/dev/null) || colors=0
  if [[ ${COLORTERM:-} == truecolor || ${COLORTERM:-} == 24bit ]] || (( colors >= 16777216 )); then
    MACHINES_COLOR=true
    truecolor=true
  elif (( colors >= 8 )); then
    MACHINES_COLOR=true
  fi
fi
readonly MACHINES_COLOR truecolor

while (( $# )); do
  case "$1" in
    --min-gen=*|--max-gen=*|--min-cpu=*|--max-cpu=*|--arch=*|--family=*)
      set -- "${1%%=*}" "${1#*=}" "${@:2}"
      ;;
  esac
  case "$1" in
    -g|--min-gen|-G|--max-gen|-c|--min-cpu|-C|--max-cpu)
      [[ ${2-} =~ ^[1-9][0-9]*$ ]] || fatal "$1 requires a positive integer"
      case "$1" in
        -g|--min-gen) MACHINES_MIN_GEN=$2 ;;
        -G|--max-gen) MACHINES_MAX_GEN=$2 ;;
        -c|--min-cpu) MACHINES_MIN_CPU=$2 ;;
        -C|--max-cpu) MACHINES_MAX_CPU=$2 ;;
      esac
      shift 2
      ;;
    -f|--family)
      if [[ ! ${2-} =~ ^[a-z][a-z0-9-]*(,[a-z][a-z0-9-]*)*$ ]]; then
        fatal '--family expects prefixes like c,m'
      fi
      MACHINES_FAMILY=$2
      shift 2
      ;;
    -a|--arch)
      [[ ${2-} == arm64 || ${2-} == x86_64 ]] || fatal '--arch expects arm64 or x86_64'
      MACHINES_ARCH=$2
      shift 2
      ;;
    -b|--bare-metal) MACHINES_BARE_METAL=true; shift ;;
    -p|--pmu) MACHINES_PMU=true; shift ;;
    -P|--no-pager) use_pager=false; shift ;;
    -h|--help) usage; exit 0 ;;
    *) fatal "unknown option '$1'" ;;
  esac
done
readonly MACHINES_MIN_GEN MACHINES_MAX_GEN MACHINES_MIN_CPU MACHINES_MAX_CPU
readonly MACHINES_FAMILY MACHINES_ARCH MACHINES_BARE_METAL MACHINES_PMU use_pager

if [[ -n $MACHINES_MAX_GEN ]] && (( MACHINES_MIN_GEN > MACHINES_MAX_GEN )); then
  fatal '--min-gen cannot exceed --max-gen'
fi
if [[ -n $MACHINES_MAX_CPU ]] && (( MACHINES_MIN_CPU > MACHINES_MAX_CPU )); then
  fatal '--min-cpu cannot exceed --max-cpu'
fi

progress=''
if [[ -t 1 && -t 2 ]]; then
  progress='Fetching EC2 instance types, prices and Spot Instance interruption rates...'
  if [[ $MACHINES_COLOR == true ]]; then
    printf '\033[1;34mFetching\033[0m%s\r' "${progress#Fetching}" >&2
  else
    printf '%s\r' "$progress" >&2
  fi
fi

if [[ $truecolor == true ]]; then
  MACHINES_BACKGROUND=$(terminal_background)
fi
readonly MACHINES_BACKGROUND progress

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.."
status=0
output=$(make --no-print-directory --silent list-machine-prices ARGS=) || status=$?
readonly output status
if [[ -n $progress ]]; then
  printf '%*s\r' "${#progress}" '' >&2
fi
if (( status != 0 )); then
  printf '%s\n' "$output" >&2
  exit "$status"
fi

declare -a pager
IFS=' ' read -r -a pager <<< "${PAGER:-less -FS}"
if [[ $use_pager == true && -t 1 && ${#pager[@]} -gt 0 ]] && command -v "${pager[0]}" >/dev/null; then
  if [[ $MACHINES_COLOR == true && ${pager[0]##*/} == less ]]; then
    pager+=(-R)
  fi
  "${pager[@]}" <<< "$output"
else
  printf '%s\n' "$output"
fi
