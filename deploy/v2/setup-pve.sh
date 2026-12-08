#!/usr/bin/env bash
# Prepare a fresh Proxmox VE 9 host for lab v2: no-subscription repos, the shared lab volume and
# a Debian template. The host's network is set up beforehand, and its bench config BENCH names the
# bridge on the lab network and the lab's addresses (see docs/lab-v2.md).
set -euo pipefail

BENCH=/etc/lab/bench.env
[ -f "$BENCH" ] || { echo "write $BENCH first, see docs/lab-v2.md" >&2; exit 1; }
# shellcheck source=/dev/null
. "$BENCH"
[ -d "/sys/class/net/$LAB_BRIDGE/bridge" ] || { echo "no bridge $LAB_BRIDGE" >&2; exit 1; }
ip -4 -o addr show | grep -qF " $LAB_HOST_IP/" \
  || { echo "this host does not have $LAB_HOST_IP on the lab network" >&2; exit 1; }

# repos: enterprise off, no-subscription on
for f in /etc/apt/sources.list.d/pve-enterprise.sources /etc/apt/sources.list.d/ceph.sources; do
  [ -f "$f" ] && ! grep -q '^Enabled: false' "$f" && echo 'Enabled: false' >> "$f"
done
cat > /etc/apt/sources.list.d/proxmox.sources <<EOF
Types: deb
URIs: http://download.proxmox.com/debian/pve
Suites: trixie
Components: pve-no-subscription
Signed-By: /usr/share/keyrings/proxmox-archive-keyring.gpg
EOF
apt-get update -q >/dev/null

# shared lab volume for lab-control and the sessions, owned by `lab` (uid 1000) as unprivileged
# containers map it
install -d -o 101000 -g 101000 /srv/lab

# Debian 13 container template
pveam update >/dev/null
tmpl=$(pveam available --section system | awk '/debian-13-standard_.*_amd64/ {print $2}' | sort -V | tail -1)
pveam list local | grep -q "$tmpl" || pveam download local "$tmpl" >/dev/null
echo "template: $tmpl"
