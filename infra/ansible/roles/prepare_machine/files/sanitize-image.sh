#!/usr/bin/env bash

# Removes credentials, SSH host keys and logs before capturing the benchmark AMI.
# First checks the EC2 builder's identity and aborts if a benchmark checkout is present.

set -Eeuo pipefail
shopt -s nullglob
IFS=$'\n\t'

fatal() {
  local -r message="${1:?missing error message}"
  printf -- '** ERROR: %s\n' "$message" >&2
  exit 1
}

readonly builder_account_id="${BUILDER_ACCOUNT_ID:?missing builder account ID}"
readonly builder_image_id="${BUILDER_IMAGE_ID:?missing builder source AMI ID}"
readonly builder_instance_id="${BUILDER_INSTANCE_ID:?missing builder instance ID}"
readonly builder_region="${BUILDER_REGION:?missing builder region}"
readonly benchmark_user="${BENCHMARK_USER:?missing benchmark user}"
readonly benchmark_checkout="${BENCHMARK_CHECKOUT:?missing benchmark checkout name}"

readonly -a metadata_curl=(curl -q --noproxy '*' --fail --silent --show-error --max-time 3)
readonly metadata_url=http://169.254.169.254/latest
if ! token="$("${metadata_curl[@]}" --request PUT \
  --header 'X-aws-ec2-metadata-token-ttl-seconds: 60' "${metadata_url}/api/token")"; then
  fatal "Failed to request an EC2 metadata token."
fi
readonly token
if ! identity="$("${metadata_curl[@]}" --header "X-aws-ec2-metadata-token: ${token}" \
  "${metadata_url}/dynamic/instance-identity/document")"; then
  fatal "Failed to read the EC2 instance identity."
fi
readonly identity
if ! jq -e \
  --arg account "${builder_account_id}" \
  --arg image "${builder_image_id}" \
  --arg instance "${builder_instance_id}" \
  --arg region "${builder_region}" \
  '.accountId == $account and .imageId == $image and .instanceId == $instance and .region == $region' \
  <<< "${identity}" >/dev/null; then
  fatal "EC2 instance identity does not match the builder approved for capture."
fi

if ! benchmark_home="$(getent passwd "${benchmark_user}" | cut -d : -f 6)"; then
  fatal "Failed to look up the home directory for '${benchmark_user}'."
fi
readonly benchmark_home
if [[ "${benchmark_user}" != ubuntu || "${benchmark_home}" != /home/ubuntu ||
  -L "${benchmark_home}" || "$(stat -c %U -- "${benchmark_home}")" != ubuntu ]]; then
  fatal "The builder does not have the expected Ubuntu home directory."
fi
readonly checkout_path="${benchmark_home}/${benchmark_checkout}"
if [[ -e "${checkout_path}" || -L "${checkout_path}" ]]; then
  fatal "The builder contains a benchmark checkout."
fi

systemctl disable --now bench-deadline.timer
systemctl stop bench-deadline.service systemd-random-seed.service
cloud-init clean --logs --machine-id --seed --configs all
apt-get clean

declare -a cleanup_paths=(
  /etc/systemd/system/bench-deadline.{service,timer}
  /etc/systemd/system/timers.target.wants/bench-deadline.timer
  /var/lib/systemd/timers/stamp-bench-deadline.timer
  /etc/cloud/cloud.cfg.d/99-benchmark-hostname.cfg
  /etc/hostname
  /etc/ssh/ssh_host_*_key{,.pub}
  /etc/ssh/sshd_config.d/50-cloud-init.conf
  /etc/netplan/50-cloud-init.yaml
  /etc/NetworkManager/conf.d/{99-cloud-init,30-cloud-init-ip6-addr-gen-mode}.conf
  /etc/NetworkManager/system-connections/cloud-init-*.nmconnection
  /etc/systemd/network/10-cloud-init-*.network
  /etc/network/interfaces.d/50-cloud-init.cfg
  /var/lib/systemd/random-seed
  /var/lib/systemd/network/*.lease
  /var/lib/dhcp/*.leases
  /var/lib/cloud/*
)

for home in "${benchmark_home}" /root; do
  cleanup_paths+=(
    "$home"/{.ssh,.aws,.gnupg,.ansible,.cache,.swiftpm,.build}
    "$home"/{.config,.local/share}/org.swift.swiftpm
    "$home"/.local/share/swiftly/{post-install,post-install-*,verify-*,*.tar.gz}
    "$home"/.{bash,zsh,less,python,vim}_history
    "$home"/.viminfo
  )
done
readonly cleanup_paths

rm -rf -- "${cleanup_paths[@]}"
ln -sfn /etc/machine-id /var/lib/dbus/machine-id
sed -i -E '/^127[.]0[.]1[.]1[[:space:]]/d' /etc/hosts
systemctl daemon-reload

journalctl --rotate
rm -rf -- /var/log/journal/*
find /var/log -xdev -type f -exec truncate -s 0 -- {} +
find /tmp /var/tmp -xdev -mindepth 1 -maxdepth 1 -exec rm -rf -- {} +

if [[ "$(< /etc/machine-id)" != uninitialized ]]; then
  fatal "Image cleanup failed to reset /etc/machine-id."
fi
if [[ "$(readlink /var/lib/dbus/machine-id)" != /etc/machine-id ]]; then
  fatal "The D-Bus machine ID does not link to /etc/machine-id."
fi
if grep -Eq '^127[.]0[.]1[.]1[[:space:]]' /etc/hosts; then
  fatal "Image cleanup left the builder hostname in /etc/hosts."
elif [[ $? -ne 1 ]]; then
  fatal "Failed to check /etc/hosts after image cleanup."
fi
if systemctl is-active --quiet bench-deadline.timer bench-deadline.service; then
  fatal "The builder deadline timer or service is still active."
fi
for path in "${cleanup_paths[@]}"; do
  if [[ -e "${path}" || -L "${path}" ]]; then
    fatal "Image cleanup left ${path}"
  fi
done
sync
