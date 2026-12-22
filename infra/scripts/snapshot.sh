#!/usr/bin/env bash

# Takes a snapshot of the working tree for rsync, including uncommitted changes.
# Uses a temporary Git index so the checkout's staged changes stay intact.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

readonly repository="${BENCH_SYNC_REPOSITORY:?missing repository directory}"
readonly workspace="${BENCH_SYNC_WORKSPACE:?missing snapshot workspace}"
readonly python="${BENCH_SYNC_PYTHON:?missing Ansible Python executable}"
readonly manifest="$workspace/sync-files"
stage_script="$(dirname -- "${BASH_SOURCE[0]}")/../ansible/playbooks/files/sync.py"
readonly stage_script

if [[ ${1-} != add ]]; then
  printf 'Expected git add arguments for the snapshot index.\n' >&2
  exit 2
fi

commit=$(git -C "$repository" rev-parse --verify HEAD)
base_tree=$(git -C "$repository" rev-parse --verify "$commit^{tree}")
readonly commit base_tree

export GIT_INDEX_FILE="$workspace/snapshot.index"
git -C "$repository" read-tree "$commit"
git -C "$repository" "$@"
tree=$(git -C "$repository" write-tree)
readonly tree

(
  umask 077
  set -C
  : > "$manifest"
)
"$python" "$stage_script" stage "$repository" "$tree" "$workspace/checkout" > "$manifest"
jq -cn --arg commit "$commit" --arg tree "$tree" --arg base "$base_tree" \
  '{commit: $commit, tree: $tree, dirty: ($tree != $base)}'
