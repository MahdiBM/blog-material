#!/usr/bin/env bash

# Reports or sets the CPU frequency governor, latency target and boost where supported.
# 'stable' disables boost for more consistent timings. 'burstable' enables it.

set -Eeuo pipefail
umask 077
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

warn() {
  local -r message="${1:?missing warning message}"
  printf -- '** %sWARNING:%s %s\n' "$yellow" "$reset" "$message" >&2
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

usage() {
  printf -- 'Usage: %sperf-mode get\n       perf-mode set stable|burstable%s\n' "$cyan" "$reset" >&2
  exit 1
}

readonly cpufreq_path=/sys/devices/system/cpu/cpufreq
readonly intel_pstate_no_turbo_path=/sys/devices/system/cpu/intel_pstate/no_turbo
readonly cpu_dma_latency_path=/dev/cpu_dma_latency
readonly stable_governor=performance burstable_governor=powersave
readonly stable_latency=1 burstable_latency=200

if [[ -e "${cpufreq_path}/boost" ]]; then
  readonly boost_path="${cpufreq_path}/boost" boost_name="cpufreq boost" boost_enabled=1
elif [[ -e "${intel_pstate_no_turbo_path}" ]]; then
  readonly boost_path="${intel_pstate_no_turbo_path}" boost_name="intel_pstate no_turbo" boost_enabled=0
else
  readonly boost_path=''
fi

current_mode() {
  local -ar policies=("${cpufreq_path}"/policy*)
  local policy governor previous_governor=''

  if [[ "${#policies[@]}" -eq 0 ]]; then
    report_without_governor
    return 1
  fi

  for policy in "${policies[@]}"; do
    if ! IFS= read -r governor 2>/dev/null < "${policy}/scaling_governor" || [[ -z "${governor}" ]]; then
      fatal "Failed to read the cpufreq governor from '${policy}/scaling_governor'."
    fi
    if [[ -n "${previous_governor}" && "${governor}" != "${previous_governor}" ]]; then
      fatal "Mixed cpufreq governors '${previous_governor}' and '${governor}'."
    fi
    previous_governor="${governor}"
  done

  case "${governor}" in
    "${stable_governor}") printf -- 'stable\n' ;;
    "${burstable_governor}") printf -- 'burstable\n' ;;
    *) fatal "Unknown cpufreq governor '${governor}'." ;;
  esac
  return 0
}

report_without_governor() {
  local latency matching_mode

  if [[ -n "${boost_path}" ]]; then
    log "This host exposes no cpufreq governor."
    check_boost_control "${boost_path}"
  else
    log "This host exposes no cpufreq governor or CPU boost control."
  fi

  if [[ ! -e "${cpu_dma_latency_path}" ]]; then
    log "PM QoS CPU latency is unavailable on this host."
    return 0
  fi

  latency="$(read_cpu_latency)" || return 0
  case "${latency}" in
    "${stable_latency}") matching_mode=stable ;;
    "${burstable_latency}") matching_mode=burstable ;;
    *)
      warn "The effective PM QoS latency of ${latency} µs matches neither stable nor burstable mode."
      return 0
      ;;
  esac

  log "The effective PM QoS latency of ${latency} µs matches ${cyan}${matching_mode}${reset} mode."
  warn "Latency alone cannot confirm the mode."
  return 0
}

read_cpu_latency() {
  local -a read_latency=(/usr/bin/od -Ad -N4 -td4 "${cpu_dma_latency_path}")
  local -r four_byte_read='^0+[[:space:]]+(-?[0-9]+)[[:space:]]+0*4$'
  local output

  if [[ ! -r "${cpu_dma_latency_path}" ]]; then
    read_latency=(sudo -n "${read_latency[@]}")
  fi

  if ! output="$("${read_latency[@]}" 2>/dev/null)" || [[ ! "${output}" =~ ${four_byte_read} ]]; then
    warn "Failed to read the effective CPU latency from '${cpu_dma_latency_path}'."
    return 1
  fi
  printf -- '%s\n' "${BASH_REMATCH[1]}"
  return 0
}

check_boost_control() {
  local -r path="${1:?check_boost_control requires a path}"
  local -r expected="${2:-}"
  local actual

  if ! IFS= read -r actual 2>/dev/null < "${path}" || [[ "${actual}" != [01] ]]; then
    warn "Failed to read CPU boost from '${path}'."
  elif [[ -z "${expected}" ]]; then
    if [[ "${actual}" == "${boost_enabled}" ]]; then
      log "CPU boost is enabled."
    else
      log "CPU boost is disabled."
    fi
  elif [[ "${actual}" != "${expected}" ]]; then
    if [[ "${cpufreq_boost}" == 0 ]]; then
      warn "CPU boost is enabled, expected disabled."
    else
      warn "CPU boost is disabled, expected enabled."
    fi
  fi
  return 0
}

set_pm_qos() {
  local -r latency="${1:?set_pm_qos requires a cpu_dma_latency value}"

  if [[ ! -e "${cpu_dma_latency_path}" ]]; then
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
  local -ar governor_files=("${cpufreq_path}"/policy*/scaling_available_governors)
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

readonly action="${1:-}"
case "${action}" in
  get)
    [[ "$#" -eq 1 ]] || usage
    if ! mode="$(current_mode)"; then
      printf -- 'unknown\n'
      exit 1
    fi
    ;;
  set)
    [[ "$#" -eq 2 ]] || usage
    mode="$2"
    ;;
  *) usage ;;
esac
readonly mode

case "${mode}" in
  stable)
    readonly cpufreq_governor="${stable_governor}" cpu_dma_latency="${stable_latency}"
    readonly cpufreq_boost=0 intel_pstate_no_turbo=1
    ;;
  burstable)
    readonly cpufreq_governor="${burstable_governor}" cpu_dma_latency="${burstable_latency}"
    readonly cpufreq_boost=1 intel_pstate_no_turbo=0
    ;;
  *)
    error "Unknown mode '${mode}'."
    usage
    ;;
esac

if [[ "${boost_path}" == "${intel_pstate_no_turbo_path}" ]]; then
  readonly boost_value="${intel_pstate_no_turbo}"
else
  readonly boost_value="${cpufreq_boost}"
fi

if [[ "${action}" == get ]]; then
  printf -- '%s\n' "${mode}"
  if [[ -n "${boost_path}" ]]; then
    check_boost_control "${boost_path}" "${boost_value}"
  fi
  if [[ -e "${cpu_dma_latency_path}" ]] && effective_latency="$(read_cpu_latency)" \
    && [[ "${effective_latency}" != "${cpu_dma_latency}" ]]; then
    warn "Effective CPU latency is ${effective_latency} µs, expected ${cpu_dma_latency} µs."
  fi
  exit 0
fi

command -v sudo >/dev/null 2>&1 || fatal "sudo is required to set ${mode} mode."

log "${cyan}${mode}${reset} mode requested."
set_pm_qos "${cpu_dma_latency}"
set_cpufreq_governor "${cpufreq_governor}"

if [[ -n "${boost_path}" ]]; then
  set_boost_control "${boost_path}" "${boost_value}"
  log "${green}applied:${reset} ${boost_name}=${boost_value}"
else
  log "${yellow}not supported${reset} on this host: cpufreq boost=${cpufreq_boost} or intel_pstate no_turbo=${intel_pstate_no_turbo}"
fi
