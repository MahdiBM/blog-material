#!/usr/bin/env bash

# Checks Clang and SwiftPM, then compiles and runs a small Swift program.
# Exit code 42 tells Ansible a required tool is missing or isn't executable.

set -Eeuo pipefail
shopt -s failglob
IFS=$'\n\t'

readonly toolchain_version="${SWIFT_PROBE_TOOLCHAIN:?missing Swift toolchain version}"
readonly toolchains_directory="${SWIFTLY_TOOLCHAINS_DIR:?missing Swiftly toolchains directory}"
readonly toolchain_bin="${toolchains_directory}/${toolchain_version}/usr/bin"
readonly swiftly_bin="${SWIFTLY_BIN_DIR:?missing Swiftly bin directory}"

for executable in "${toolchain_bin}"/{clang,swiftc,swift-package} "${swiftly_bin}"/{swift,swiftc,swift-package,swiftly}; do
  if [[ ! -x "${executable}" ]]; then
    printf 'Missing executable %s\n' "${executable}" >&2
    exit 42
  fi
done

workspace="$(mktemp -d "${SWIFT_PROBE_WORKSPACE_ROOT:?missing Swift probe workspace root}/verify-XXXXXXXX")"
readonly workspace
trap 'rm -rf -- "${workspace}"' EXIT
cd "${workspace}"

printf '%s\n' "${toolchain_version}" > .swift-version
"${toolchain_bin}/clang" --version >/dev/null || exit 1
"${swiftly_bin}/swift" package --version >/dev/null || exit 1
"${swiftly_bin}/swiftc" -o probe - <<'SWIFT' || exit 1
print("Swift is ready")
SWIFT
result="$(./probe)" || exit 1
test "${result}" = 'Swift is ready'
