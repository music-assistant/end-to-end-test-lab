#!/usr/bin/env bash
# Prepare a fresh Proxmox VE 9 host for lab v2: no-subscription repos, esptool in /opt/esptool, the
# shared lab volume and a Debian template. The host's network is set up beforehand, and its bench
# config BENCH names the bridge on the lab network and the lab's addresses (see docs/lab-v2.md).
# LAB_CACHE_GB adds the sessions' build cache, a volume of that many GB; running this again on a set
# up host adds it there. Sessions mount it with this version's lab-session helper, which
# setup-lab-control.sh installs.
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
# for the lab-usb helper, which flashes and resets the bench's ESP32 devices over USB: upstream
# esptool, as Debian's lacks the flasher stubs of the ESP32 and ESP32-S3
DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-venv >/dev/null
python3 -m venv /opt/esptool
/opt/esptool/bin/pip install -q --disable-pip-version-check esptool==5.7.0 >/dev/null

# shared lab volume for lab-control and the sessions, owned by `lab` (uid 1000) as unprivileged
# containers map it
install -d -o 101000 -g 101000 /srv/lab

# the build cache lab-session gives every session, a thin volume in local-lvm (pve/data) so builds
# cannot fill the root filesystem that holds /srv/lab
if [ -n "${LAB_CACHE_GB:-}" ]; then
  if ! lvs pve/lab-cache >/dev/null 2>&1; then
    lvcreate -q -V "${LAB_CACHE_GB}G" -T pve/data -n lab-cache
    mkfs.ext4 -q -L lab-cache /dev/pve/lab-cache
  fi
  grep -q ' /srv/lab-cache ' /etc/fstab \
    || echo '/dev/pve/lab-cache /srv/lab-cache ext4 defaults,nofail 0 2' >> /etc/fstab
  systemctl daemon-reload
  # the mount point stays root's, so a volume that did not mount is no cache a session can fill
  install -d /srv/lab-cache
  mountpoint -q /srv/lab-cache || mount /srv/lab-cache
  chown 101000:101000 /srv/lab-cache
fi

# Debian 13 container template
pveam update >/dev/null
tmpl=$(pveam available --section system | awk '/debian-13-standard_.*_amd64/ {print $2}' | sort -V | tail -1)
pveam list local | grep -q "$tmpl" || pveam download local "$tmpl" >/dev/null
echo "template: $tmpl"
