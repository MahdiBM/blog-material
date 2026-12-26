#!/usr/bin/env bash

# Prints the command summary shown by 'make' and 'make help'.
# Uses the AWS profile from the Makefile and the session limits from the option parser.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

source "$(dirname -- "${BASH_SOURCE[0]}")/lib/options.sh"
source "$(dirname -- "${BASH_SOURCE[0]}")/lib/terminal.sh"

readonly aws_profile="${1?missing AWS profile}"

if supports_color 1; then
  readonly cyan=$'\033[1;36m' reset=$'\033[0m'
else
  readonly cyan='' reset=''
fi

set -- \
  'make install' 'install the pinned tools and create infra/config.local.json if missing' \
  'make aws ARGS="..."' "run the AWS CLI through mise with the $aws_profile profile" \
  "make aws ARGS='login'" "sign in to AWS with the $aws_profile profile" \
  'make prepare-for-bootstrap' 'print AWS commands for Standard quotas, access to Spot Instances and cost tags' \
  'make check-quota' 'show Standard vCPU quotas, request history and access to Spot Instances' \
  'make list-machines' "compare EC2 instance types and prices (see ${cyan:-\`}make list-machines ARGS=--help${reset:-\`})" \
  'make bootstrap' 'set up alerts, the budget and prepared AMIs (see infra/README.md)' \
  '    -s, --ssh-ip <ranges>' 'allow SSH to AMI builders from self-ip or comma-separated CIDRs' \
  'make unbootstrap' 'remove AMIs, snapshots and shared resources after session cleanup' \
  "make up ARGS='-n <name> -t <type>'" 'create, set up and sync a new instance (Spot by default)' \
  "make up ARGS='-n <name>'" 'resume setup of an existing session' \
  '    -n, --name <name>' 'choose a session name, also used as the instance hostname' \
  '    -t, --type <type>' 'launch a new instance, omit to resume' \
  '    -H, --hours <hours>' "set the session length ($min_duration to $max_hours hours, default $default_hours hours)" \
  '    -m, --market <name>' 'choose spot (default) or on-demand' \
  '    -z, --zone <zone>' 'choose an availability zone' \
  '    -s, --ssh-ip <ranges>' 'allow SSH from self-ip or comma-separated CIDRs' \
  "make extend ARGS='-n <name> -H <hours>'" 'show costs and extend an existing session' \
  '    -H, --additional-hours <hours>' "add at least $min_duration, up to $max_hours hours remaining" \
  "make sync ARGS='-n <name>'" 'copy the checkout again, uncommitted changes included' \
  "make ssh ARGS='-n <name>'" 'open a shell in ~/mahdibm-materials on the instance' \
  'make status' 'show costs and check AWS for untracked instances and disks' \
  "make status ARGS='-n <name>'" 'show one session, its hourly and scheduled costs and time left' \
  'make down' 'review and remove all benchmark sessions' \
  "make down ARGS='-n <name>'" 'remove one session or abandoned AMI builder and verify cleanup' \
  'make down ARGS=--all-sessions' 'remove all benchmark sessions without prompting' \
  'make check' 'lint and test Terraform and Ansible' \
  'make <target> ARGS="..."' 'put Ansible or Terraform options after -- (ssh uses -- before a remote command)'

printf "${cyan}%-44s${reset}%s\n" "$@"
