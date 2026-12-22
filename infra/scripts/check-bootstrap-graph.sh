#!/usr/bin/env bash

# Checks that Terraform applies the alerts topic policy last during bootstrap.
# 'make up' and 'make extend' use the policy ID to tell whether bootstrap finished.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

source "$(dirname -- "${BASH_SOURCE[0]}")/lib/terminal.sh"

readonly bootstrap_directory="${1:?missing bootstrap directory}"
readonly terraform_data_directory="${2:?missing Terraform data directory}"

graph=$(
  TF_WORKSPACE=check-bootstrap-graph TF_DATA_DIR="$terraform_data_directory" \
    terraform "-chdir=$bootstrap_directory" graph
)
readonly graph

final_nodes=$(awk -F '"' '
  /^[[:space:]]*"/ { nodes[$2] = 1 }
  $3 ~ /->/ { dependencies[$4] = 1 }
  END { for (node in nodes) if (!(node in dependencies)) print node }' <<< "$graph")
readonly final_nodes

if [[ $final_nodes != aws_sns_topic_policy.alerts ]]; then
  red='' cyan='' reset=''
  if supports_color 2; then
    red=$'\033[1;31m' cyan=$'\033[1;36m' reset=$'\033[0m'
  fi
  printf 'Expected %saws_sns_topic_policy.alerts%s to be the only final bootstrap resource. Found:\n%s%s%s\n' \
    "$cyan" "$reset" "$red" "$final_nodes" "$reset" >&2
  exit 1
fi
