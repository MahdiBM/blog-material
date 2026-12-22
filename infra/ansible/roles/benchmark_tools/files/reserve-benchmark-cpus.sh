#!/usr/bin/env bash

# Confines system services to CPU 0 and user sessions to the other online CPUs.
# Leaves CPU affinity unchanged if only CPU 0 is online.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

if [[ -t 2 && -z ${NO_COLOR:-} && ${TERM:-dumb} != dumb && $(tput colors 2>/dev/null) -ge 8 ]]; then
  readonly red=$'\033[1;31m' reset=$'\033[0m' green=$'\033[1;32m' yellow=$'\033[1;33m'
else
  readonly red='' reset='' green='' yellow=''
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

readonly benchmark_slice=user.slice
readonly evicted_units=(system.slice init.scope)

if [[ "${EUID}" -ne 0 ]]; then
  fatal "reserve-benchmark-cpus must run as root."
fi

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

confine_to_cpus() {
  local -r unit="${1:?confine_to_cpus requires a unit name}"
  local -r cpu_list="${2:?confine_to_cpus requires a CPU list}"

  if ! systemctl set-property --runtime "${unit}" "AllowedCPUs=${cpu_list}"; then
    fatal "Failed to confine '${unit}' to CPUs '${cpu_list}'."
  fi

  log "${green}Confined${reset} ${unit} to CPUs ${cpu_list}."

  return 0
}

reserved_cpus="$(reserved_cpu_list)"
readonly reserved_cpus

if [[ -z "${reserved_cpus}" ]]; then
  log "${yellow}Only CPU 0${reset} is online; leaving every unit unconfined."
  exit 0
fi

for unit in "${evicted_units[@]}"; do
  confine_to_cpus "${unit}" 0
done

confine_to_cpus "${benchmark_slice}" "${reserved_cpus}"

log "${green}Reserved${reset} CPUs ${reserved_cpus} for ${benchmark_slice}."
