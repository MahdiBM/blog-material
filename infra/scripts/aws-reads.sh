#!/usr/bin/env bash

# Runs a batch of read-only AWS CLI commands in parallel for Ansible.
# Takes named queries as JSON and returns each command's exit status, stdout and stderr.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

export AWS_PAGER='' AWS_CLI_AUTO_PROMPT=off
readonly max_parallel=4
declare -A running=()
declare -a arguments=()
declare -a results=()

cleanup() {
  local pid
  for pid in "${!running[@]}"; do
    kill "$pid" 2>/dev/null || true
  done
  wait
  rm -rf -- "$workspace"
  return 0
}

finish_read() {
  local pid status=0
  wait -n -p pid || status=$?
  local -r index="${running[${pid:?missing completed AWS process}]}"
  unset 'running[$pid]'
  results+=(
    --argjson "rc$index" "$status"
    --rawfile "stdout$index" "$workspace/$index.stdout"
    --rawfile "stderr$index" "$workspace/$index.stderr"
  )
  return 0
}

umask 077
workspace="$(mktemp -d)"
readonly workspace
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

cat > "$workspace/batch.json"
jq --slurp --raw-output0 '
  def string_array: type == "array" and all(.[]; type == "string");
  if length != 1 then error("Expected a single AWS read batch.") end
  | .[0]
  | if (.queries | type) != "object" or (keys - ["queries", "optional", "allow_missing"]) != []
       or (has("optional") and (.optional | string_array | not))
       or (has("allow_missing") and (.allow_missing | string_array | not))
    then error("Invalid AWS read batch.") end
  | {
      cloudwatch: ["describe-alarms"],
      ec2: ["describe-instances", "describe-volumes", "describe-instance-type-offerings",
            "describe-subnets", "describe-spot-price-history"],
      events: ["describe-rule"],
      iam: ["get-role"],
      pricing: ["get-products"],
      resourcegroupstaggingapi: ["get-resources"],
      scheduler: ["list-schedules", "list-schedule-groups"],
      "service-quotas": ["get-service-quota"]
    } as $allowed
  | .queries | to_entries[]
  | .value as $argv
  | if ($argv | string_array | not) or ($argv | length) < 2
       or ($allowed[$argv[0]] // [] | index($argv[1]) == null)
    then error("Expected an AWS read for \(.key).") end
  | ($argv | length | tostring), $argv[]
' "$workspace/batch.json" > "$workspace/commands"

index=0
while IFS= read -r -d '' count; do
  mapfile -t -d '' -n "$count" arguments
  if (( ${#running[@]} == max_parallel )); then
    finish_read
  fi
  aws "${arguments[@]}" </dev/null > "$workspace/$index.stdout" 2> "$workspace/$index.stderr" &
  running[$!]="$index"
  index=$((index + 1))
done < "$workspace/commands"
while (( ${#running[@]} )); do
  finish_read
done

jq -c "${results[@]}" '
  def output($key): $ARGS.named[$key] | sub("[\r\n]+\\z"; "");
  . as $batch | .queries | to_entries as $queries
  | reduce range($queries | length) as $index ({};
      $queries[$index] as $query
      | $query.key as $name
      | {
          rc: $ARGS.named["rc\($index)"],
          stdout: output("stdout\($index)"),
          stderr: output("stderr\($index)")
        } as $result
      | if $result.rc == 0
           or ($batch.optional // [] | index($name)) != null
           or (($batch.allow_missing // [] | index($name)) != null
               and ($result.stderr | contains("(ResourceNotFoundException)")))
        then .[$name] = $result
        else ($result | if .stderr == "" then .stdout else .stderr end) as $detail
          | "AWS \($query.value[0]) \($query.value[1]) failed.\n\($detail)\n" | halt_error(1)
        end)
' "$workspace/batch.json"
