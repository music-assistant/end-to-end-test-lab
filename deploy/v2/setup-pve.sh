#!/usr/bin/env bash
# Prepare a fresh Proxmox VE 9 host for lab v2: no-subscription repos, the lab segment with NAT,
# the shared lab volume and a Debian template.
set -euo pipefail

LAB_CIDR="${LAB_CIDR:-10.50.0.1/24}"
LAB_NET="${LAB_NET:-10.50.0.0/24}"
UPLINK="${UPLINK:-vmbr0}"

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

# lab segment: a bridge without ports, routed and masqueraded to the uplink
if ! grep -q '^auto vmbr1' /etc/network/interfaces; then
  cat >> /etc/network/interfaces <<EOF

auto vmbr1
iface vmbr1 inet static
	address ${LAB_CIDR}
	bridge-ports none
	bridge-stp off
	bridge-fd 0
	post-up   echo 1 > /proc/sys/net/ipv4/ip_forward
	post-up   iptables -t nat -A POSTROUTING -s '${LAB_NET}' -o ${UPLINK} -j MASQUERADE
	post-down iptables -t nat -D POSTROUTING -s '${LAB_NET}' -o ${UPLINK} -j MASQUERADE
EOF
  ifreload -a
fi

# shared lab volume for lab-control and the sessions, owned by `lab` (uid 1000) as unprivileged
# containers map it
install -d -o 101000 -g 101000 /srv/lab

# Debian 13 container template
pveam update >/dev/null
tmpl=$(pveam available --section system | awk '/debian-13-standard_.*_amd64/ {print $2}' | sort -V | tail -1)
pveam list local | grep -q "$tmpl" || pveam download local "$tmpl" >/dev/null
echo "template: $tmpl"
ip -br addr show vmbr1
