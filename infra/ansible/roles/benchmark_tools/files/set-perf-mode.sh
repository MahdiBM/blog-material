#!/usr/bin/env bash

# Sets the CPU frequency governor, latency target and boost where supported.
# 'performance' disables boost for more consistent timings. 'powersave' enables it.

set -Eeuo pipefail
shopt -s nullglob
IFS=$'\n\t'

if [[ -t 2 && -z ${NO_COLOR:-} && ${TERM:-dumb} != dumb && $(tput colors 2>/dev/null) -ge 8 ]]; then
  readonly red=$'\033[1;31m' reset=$'\033[0m' green=$'\033[1;32m' yellow=$'\033[1;33m' cyan=$'\033[1;36m'
else
  readonly red='' reset='' green='' yellow='' cyan=''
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

readonly mode="${1:?${red}Missing mode argument.${reset} Expected 'performance' or 'powersave'.}"
readonly cpufreq_boost_path=/sys/devices/system/cpu/cpufreq/boost
readonly intel_pstate_no_turbo_path=/sys/devices/system/cpu/intel_pstate/no_turbo

case "${mode}" in
  performance) readonly cpu_dma_latency=1 cpufreq_boost=0 intel_pstate_no_turbo=1 ;;
  powersave) readonly cpu_dma_latency=200 cpufreq_boost=1 intel_pstate_no_turbo=0 ;;
  *) fatal "Unknown mode '${mode}'. Expected 'performance' or 'powersave'." ;;
esac

command -v sudo >/dev/null 2>&1 || fatal "sudo is required to set the performance mode."

set_pm_qos() {
  local -r latency="${1:?set_pm_qos requires a cpu_dma_latency value}"

  if [[ ! -e /dev/cpu_dma_latency ]]; then
    log "${yellow}not supported${reset} on this host: PM QoS cpu_dma_latency=${latency}"
    return 0
  fi

  if ! sudo -n /usr/libexec/tuned/pmqos-static.py "cpu_dma_latency=${latency}"; then
    fatal "Failed to set PM QoS cpu_dma_latency=${latency}."
  fi

  log "${green}applied:${reset} PM QoS cpu_dma_latency=${latency}"
  return 0
}

set_cpufreq_governor() {
  local -r governor="${1:?set_cpufreq_governor requires a governor name}"
  local -ar governor_files=(/sys/devices/system/cpu/cpufreq/policy*/scaling_available_governors)
  local governor_file available_governors

  if [[ "${#governor_files[@]}" -eq 0 ]]; then
    log "${yellow}not supported${reset} on this host: cpufreq governor '${governor}'"
    return 0
  fi

  for governor_file in "${governor_files[@]}"; do
    if ! IFS= read -r available_governors < "${governor_file}"; then
      fatal "Failed to read available governors from '${governor_file}'."
    fi
    if [[ " ${available_governors} " != *" ${governor} "* ]]; then
      log "${yellow}not supported${reset} by '${governor_file}': cpufreq governor '${governor}'"
      return 0
    fi
  done

  if ! sudo -n /usr/bin/cpupower frequency-set -g "${governor}" >/dev/null; then
    fatal "Failed to set cpufreq governor '${governor}'."
  fi

  log "${green}applied:${reset} cpufreq governor '${governor}'"
  return 0
}

set_boost_control() {
  local -r path="${1:?set_boost_control requires a path}"
  local -r value="${2:?set_boost_control requires 0 or 1}"

  if ! printf -- '%s\n' "${value}" | sudo -n /usr/bin/tee "${path}" >/dev/null; then
    fatal "Failed to write '${value}' to '${path}'."
  fi

  return 0
}

log "${cyan}${mode}${reset} mode requested."
set_pm_qos "${cpu_dma_latency}"

set_cpufreq_governor "${mode}"

if [[ -e "${cpufreq_boost_path}" ]]; then
  set_boost_control "${cpufreq_boost_path}" "${cpufreq_boost}"
  log "${green}applied:${reset} cpufreq boost=${cpufreq_boost}"
elif [[ -e "${intel_pstate_no_turbo_path}" ]]; then
  set_boost_control "${intel_pstate_no_turbo_path}" "${intel_pstate_no_turbo}"
  log "${green}applied:${reset} intel_pstate no_turbo=${intel_pstate_no_turbo}"
else
  log "${yellow}not supported${reset} on this host: cpufreq boost=${cpufreq_boost} or intel_pstate no_turbo=${intel_pstate_no_turbo}"
fi
