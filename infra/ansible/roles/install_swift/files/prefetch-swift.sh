#!/usr/bin/env bash

# Reads the Swift frontend and dependency scanner into the page cache during setup.
# Skips prefetching unless available memory is at least twice their combined size.

set -Eeuo pipefail
umask 077
shopt -s failglob
IFS=$'\n\t'

[[ $# -eq 1 ]] || exit 2
readonly toolchain_usr="${1:?missing Swift toolchain root}/usr"
readonly -a targets=(
  "${toolchain_usr}/lib/swift/host/compiler/lib_InternalSwiftScan.so"
  "${toolchain_usr}/bin/swift-frontend"
)
readonly block_kib=256 blocks_per_chunk=16
readonly chunk_bytes=$((block_kib * 1024 * blocks_per_chunk))
readonly max_total_bytes=$((512 * 1024 * 1024))

declare -a chunks=()
total_bytes=0
for target in "${targets[@]}"; do
  [[ -f "${target}" && ! -L "${target}" && -r "${target}" ]] || exit 0
  size="$(stat -c '%s' -- "${target}" 2>/dev/null)" || exit 0
  [[ "${size}" =~ ^[1-9][0-9]*$ ]] || exit 0
  ((size <= max_total_bytes - total_bytes)) || exit 0
  total_bytes=$((total_bytes + size))
  chunks+=("$(((size + chunk_bytes - 1) / chunk_bytes))")
done
readonly -a chunks
readonly total_bytes

available_kib="$(awk '$1 == "MemAvailable:" { print $2; exit }' /proc/meminfo 2>/dev/null)" || exit 0
readonly available_kib
[[ "${available_kib}" =~ ^[1-9][0-9]*$ ]] || exit 0
((available_kib >= (2 * total_bytes + 1023) / 1024)) || exit 0

for ((chunk = 0; chunk < chunks[0] || chunk < chunks[1]; chunk++)); do
  for index in "${!targets[@]}"; do
    ((chunk < chunks[index])) || continue
    position=$((chunk % 2 == 0 ? chunk / 2 : chunks[index] - 1 - chunk / 2))
    printf '%s\0' "if=${targets[index]}" "skip=$((position * blocks_per_chunk))" "count=${blocks_per_chunk}"
  done
done | xargs -0 -n 3 -P 8 dd bs="${block_kib}K" status=none of=/dev/null 2>/dev/null
