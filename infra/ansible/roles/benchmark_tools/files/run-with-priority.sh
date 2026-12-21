#!/usr/bin/env bash

# Runs a command at real-time priority, leaving CPU 0 to the system when possible.
# Set BENCHMARK_CPUS to choose the CPUs explicitly.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

if [[ -t 2 && -z ${NO_COLOR:-} && ${TERM:-dumb} != dumb && $(tput colors 2>/dev/null) -ge 8 ]]; then
  readonly red=$'\033[1;31m' reset=$'\033[0m' cyan=$'\033[1;36m'
else
  readonly red='' reset='' cyan=''
fi

log() {
  local -r message="${1:?missing log message}"
  printf -- '** %s\n' "$message" >&2
  return 0
}

error() {
  local -r message="${1:?missing error message}"
  printf -- '** %sERROR:%s %s\n' "$red" "$reset" "$message" >&2
  return 0
}

fatal() {
  local -r message="${1:?missing error message}"
  error "$message"
  exit 1
}

readonly niceness="${NICENESS:--20}"
readonly realtime_priority="${REALTIME_PRIORITY:-80}"

if [[ "$#" -eq 0 ]]; then
  fatal "No command given.
Usage: ${cyan}NICENESS=-20 REALTIME_PRIORITY=80 run-with-priority <command> [args...]${reset}"
fi

command -v renice >/dev/null 2>&1 || fatal "renice not found; util-linux is required."
command -v chrt >/dev/null 2>&1 || fatal "chrt not found; util-linux is required."
command -v taskset >/dev/null 2>&1 || fatal "taskset not found; util-linux is required."
command -v lscpu >/dev/null 2>&1 || fatal "lscpu not found; util-linux is required."

reserved_cpu_list() {
  local output cpu cpu_list="" has_cpu_zero=false

  if ! output="$(lscpu --online --parse=CPU)"; then
    fatal "lscpu failed while reading online CPUs."
  fi

  while IFS= read -r cpu; do
    case "${cpu}" in
      ""|\#*) continue ;;
      0) has_cpu_zero=true ;;
      *)
        if [[ ! "${cpu}" =~ ^[1-9][0-9]*$ ]]; then
          fatal "lscpu returned malformed online CPU data: '${cpu}'."
        fi
        cpu_list+="${cpu},"
        ;;
    esac
  done <<< "${output}"

  if [[ "${has_cpu_zero}" != true ]]; then
    [[ -n "${cpu_list}" ]] || fatal "lscpu reported no online CPUs."
    fatal "CPU 0 must be online for the system."
  fi

  printf -- '%s' "${cpu_list%,}"
  return 0
}

realtime_priority_ceiling="$(ulimit -r)"
readonly realtime_priority_ceiling

if [[ "${realtime_priority_ceiling}" != "unlimited" ]] \
  && [[ "${realtime_priority_ceiling}" -lt "${realtime_priority}" ]]; then
  fatal "Cannot use real-time priority '${realtime_priority}'; the RLIMIT_RTPRIO ceiling is '${realtime_priority_ceiling}'.
Grant '$(id -un) - rtprio ${realtime_priority}' in /etc/security/limits.d/ and log in again."
fi

if ! renice --priority "${niceness}" --pid "$$" >/dev/null; then
  fatal "Cannot set niceness to '${niceness}'; the RLIMIT_NICE ceiling is '$(ulimit -e)'.
Grant '$(id -un) - nice ${niceness}' in /etc/security/limits.d/ and log in again."
fi

printf -v command_line -- '%s ' "$@"
readonly command_line

reserved_cpus="${BENCHMARK_CPUS:-$(reserved_cpu_list)}"
readonly reserved_cpus

if [[ -z "${reserved_cpus}" ]]; then
  log "${cyan}Running${reset} at niceness ${niceness}, SCHED_FIFO priority ${realtime_priority}, on every online CPU: ${command_line% }"

  exec chrt --fifo "${realtime_priority}" "$@"
fi

log "${cyan}Running${reset} at niceness ${niceness}, SCHED_FIFO priority ${realtime_priority}, pinned to CPUs ${reserved_cpus}: ${command_line% }"

exec taskset --cpu-list "${reserved_cpus}" chrt --fifo "${realtime_priority}" "$@"
