#!/usr/bin/env bash

# Validates arguments and generates help for the selected Make target.
# Separates project options from arguments passed to Ansible, Terraform or SSH.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

readonly min_hours=0.33
readonly min_duration='20 minutes'
readonly max_hours=30
readonly default_hours=0.5

option_usage() {
  local -r target="${1:?missing Make target}"

  case "$target" in
    ssh)
      cat <<'USAGE'
usage: make ssh ARGS='-n NAME [ssh-options] [-- remote-command [arguments]]'
Put SSH options before `--` and the remote command after it.
`-n` selects a session. For OpenSSH's `-n`, use `-o StdinNull=yes`.
USAGE
      ;;
    bootstrap|unbootstrap)
      local arguments='-- terraform-options'
      if [[ $target == bootstrap ]]; then
        arguments='[--ssh-ip RANGES] [-- terraform-options]'
      fi
      printf "usage: make %s [ARGS='%s']\n" "$target" "$arguments"
      printf "Put Terraform options after \`--\`, e.g. \`make %s ARGS='-- -no-color'\`.\n" "$target"
      ;;
    up|extend|down|sync|status|prepare-for-bootstrap|check-quota|list-machine-prices)
      if [[ $target == down ]]; then
        printf "usage: make down [ARGS='(-n NAME | --all-sessions) [-- ansible-playbook-options]']\n"
      else
        printf "usage: make %s ARGS='[options] [-- ansible-playbook-options]'\n" "$target"
      fi
      printf '%s\n' "Put project options before \`--\` and Ansible options after it, e.g. \`-- -v\`."
      ;;
    *) printf 'usage: make %s [-h]\n' "$target" ;;
  esac
  return 0
}

option_help() {
  local -r target="${1:?missing Make target}"

  option_usage "$target"
  case "$target" in
    up) printf '\nCreate a session with --type or resume an existing session without it.\n' ;;
    bootstrap) printf '\nConfigure shared resources and AMIs. SSH access is only needed when building an image.\n' ;;
    down)
      printf '\n%s\n' 'Without arguments, list benchmark sessions and ask before removing them.' \
        'To remove an abandoned AMI builder, use --name.'
      ;;
  esac

  printf '\noptions:\n'
  printf '  %-31s %s\n' '-h, --help' 'show this help message and exit'
  case "$target" in
    up|extend|down|ssh|sync|status)
      printf '  %-31s %s\n' '-n, --name NAME' 'benchmark session name and instance hostname'
      ;;
  esac
  case "$target" in
    up)
      printf '  %-31s %s\n' \
        '-t, --type TYPE' 'EC2 type for a new session' \
        '-H, --hours HOURS' "initial session length ($min_duration to $max_hours hours, default $default_hours hours)" \
        '-m, --market {spot,on-demand}' 'Spot Instance (default) or On-Demand Instance' \
        '-z, --zone ZONE' 'availability zone, e.g. us-east-2b'
      ;;
    extend)
      printf '  %-31s %s\n' '-H, --additional-hours HOURS' "hours to add (at least $min_duration, up to $max_hours hours remaining)"
      ;;
    down)
      printf '  %-31s %s\n' '--all-sessions' 'remove all benchmark sessions in this checkout without prompting'
      ;;
  esac
  if [[ $target == up || $target == bootstrap ]]; then
    printf '  %-31s %s\n' '-s, --ssh-ip RANGES' 'allow SSH from self-ip (default) or comma-separated CIDRs including an IPv4 range'
  fi
  return 0
}

option_error() {
  local -r message="${1:?missing option error message}"
  printf '%s\n' "$message" >&2
  exit 2
}

ssh_needs_value() {
  local -r argument="${1:?missing SSH argument}"

  local index
  for ((index = 1; index < ${#argument}; index++)); do
    case "${argument:index:1}" in
      [46AaCfGgKkMNqsTtVvXxYyZ]) ;;
      [BbcDEeFIiJLlmOoPpQRSwW])
        if (( index + 1 == ${#argument} )); then
          return 0
        fi
        return 1
        ;;
      *) option_error "unrecognized SSH option: $argument" ;;
    esac
  done
  return 1
}

parse_options() {
  local -r target="${1:?missing Make target}"
  shift
  local -r argument_count=$#
  local -r LC_ALL=C
  local -A options=()
  local -a ssh_indices=() resume=()
  local argument flag key value consumed

  case "$target" in
    up|extend|down|ssh|sync|status|prepare-for-bootstrap|check-quota|list-machine-prices|bootstrap|unbootstrap) ;;
    *) option_error "unknown target $target" ;;
  esac

  while (( $# )); do
    argument=$1
    case "$argument" in
      --)
        shift
        resume+=(--)
        break
        ;;
      -h|--help)
        option_help "$target" | jq -Rs '{help: .}'
        return 0
        ;;
      --*) flag=${argument%%=*} ;;
      *) flag=${argument:0:2} ;;
    esac

    case "$target:$flag" in
      up:-n|up:--name|extend:-n|extend:--name|down:-n|down:--name|\
      ssh:-n|ssh:--name|sync:-n|sync:--name|status:-n|status:--name) key='session_name' ;;
      up:-t|up:--type) key='type' ;;
      up:-H|up:--hours) key='hours' ;;
      up:-m|up:--market) key='market' ;;
      up:-z|up:--zone) key='zone' ;;
      up:-s|up:--ssh-ip|bootstrap:-s|bootstrap:--ssh-ip) key='ssh_ip' ;;
      extend:-H|extend:--additional-hours) key='additional_hours' ;;
      down:--all-sessions) key='all_sessions' ;;
      ssh:-?*)
        ssh_indices+=("$((argument_count - $#))")
        if ssh_needs_value "$argument"; then
          if (( $# < 2 )) || [[ $2 == -- ]]; then
            option_error "SSH option -${argument: -1} requires a value"
          fi
          shift
          ssh_indices+=("$((argument_count - $#))")
        fi
        shift
        continue
        ;;
      ssh:*) option_error "put the remote command after --: $argument" ;;
      *) option_error "unrecognized arguments: $argument" ;;
    esac
    if [[ -v options[$key] ]]; then
      option_error "$flag cannot be used more than once"
    fi

    consumed=1
    if [[ $key == all_sessions ]]; then
      [[ $argument == "$flag" ]] || option_error "$flag does not accept a value"
      value=true
    elif [[ $argument == "$flag" ]]; then
      if (( $# < 2 )) || [[ $2 == -?* ]]; then
        option_error "argument $flag: expected one argument"
      fi
      value=$2
      consumed=2
    else
      value=${argument#"$flag"}
      value=${value#=}
    fi

    case "$key" in
      session_name|ssh_ip) resume+=("${@:1:consumed}") ;;
      type)
        if [[ ! $value =~ ^[a-z0-9-]+\.[a-z0-9-]+$ ]]; then
          option_error 'argument -t/--type: expected an EC2 instance type like c9gd.medium'
        elif [[ $value == mac* ]]; then
          option_error 'argument -t/--type: EC2 Mac instances are unsupported. They require a Dedicated Host for at least 24 hours, which makes them a poor fit for short benchmarks.'
        fi
        ;;
      hours|additional_hours)
        if [[ ! $value =~ ^(0|[1-9][0-9]{0,2})([.][0-9]+)?$ ]]; then
          option_error "argument $flag: expected a number of hours"
        elif [[ $value < $min_hours ]]; then
          option_error "argument $flag: expected at least $min_duration"
        fi
        ;;
      market)
        if [[ $value != spot && $value != on-demand ]]; then
          option_error "argument -m/--market: invalid choice: '$value' (choose from 'spot', 'on-demand')"
        fi
        ;;
      zone)
        if [[ ! $value =~ ^[a-z]{2}(-[a-z0-9]+)+-[0-9]+[a-z]$ ]]; then
          option_error 'argument -z/--zone: expected an availability zone like us-east-2b'
        fi
        ;;
    esac
    options[$key]=$value
    shift "$consumed"
  done

  case "$target" in
    up|extend|ssh|sync)
      if [[ ! -v options[session_name] ]]; then
        option_error "pass --name NAME. Run \`make status\` to list sessions."
      fi
      ;;
    down)
      if [[ -v options[session_name] && -v options[all_sessions] ]]; then
        option_error '--all-sessions and --name cannot be used together'
      fi
      if (( argument_count && ! ${#options[@]} )); then
        option_error "pass --name NAME or --all-sessions. Run \`make status\` to list sessions."
      fi
      ;;
  esac
  if [[ $target == extend && ! -v options[additional_hours] ]]; then
    option_error 'pass --additional-hours HOURS'
  fi
  if [[ $target == extend || ( $target == up && -v options[type] ) ]]; then
    local -r hours=${options[hours]:-${options[additional_hours]:-0}}
    if (( ${hours%%.*} > max_hours )) || [[ $hours == "$max_hours".*[1-9]* ]]; then
      option_error "at most $max_hours hours can be requested"
    fi
  fi

  local -a fields=()
  for key in "${!options[@]}"; do
    if [[ $key == all_sessions ]]; then
      fields+=(--argjson "$key" true)
    else
      fields+=(--arg "$key" "${options[$key]}")
    fi
  done
  jq -cn "${fields[@]}" --argjson native_start "$((argument_count - $#))" --argjson ssh_count "${#ssh_indices[@]}" \
    --args '{
      options: ($ARGS.named | del(.native_start, .ssh_count)),
      native_start: $native_start,
      ssh_indices: ($ARGS.positional[:$ssh_count] | map(tonumber)),
      resume: $ARGS.positional[$ssh_count:]
    }' -- "${ssh_indices[@]}" "${resume[@]}"
  return 0
}
