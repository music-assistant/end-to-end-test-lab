#!/usr/bin/env bash
# Create the container that becomes session-template: Debian 13, Docker-ready, user `lab` with the given keys.
# Usage: setup-session.sh <ctid> <ip/cidr> <gateway> <authorized_keys file>
set -euo pipefail

CTID="$1"; IP="$2"; GW="$3"; KEYS="$4"
tmpl=$(pveam list local | awk '/debian-13-standard_.*_amd64/ {print $1}' | sort -V | tail -1)

if ! pct status "$CTID" >/dev/null 2>&1; then
  pct create "$CTID" "$tmpl" --hostname session --unprivileged 1 --features nesting=1,keyctl=1 \
    --cores 4 --memory 6144 --swap 1024 --rootfs local-lvm:40 \
    --net0 "name=eth0,bridge=vmbr1,ip=${IP},gw=${GW}" --nameserver 1.1.1.1 \
    --onboot 0 --tags lab-v2 --ssh-public-keys "$KEYS"
  pct start "$CTID"
  sleep 5
fi

pct exec "$CTID" -- bash -c '
  set -e
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -q >/dev/null
  apt-get install -y -q sudo rsync locales >/dev/null
  sed -i "s/^# *en_US.UTF-8/en_US.UTF-8/" /etc/locale.gen && locale-gen >/dev/null
  id lab >/dev/null 2>&1 || useradd -m -s /bin/bash lab
  install -d -m 700 -o lab -g lab /home/lab/.ssh
  install -m 600 -o lab -g lab /root/.ssh/authorized_keys /home/lab/.ssh/authorized_keys
  echo "lab ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/lab && chmod 440 /etc/sudoers.d/lab
  install -d -o lab -g lab /srv/lab /srv/lab/src
'
echo "session container $CTID ready at ${IP%/*}"
