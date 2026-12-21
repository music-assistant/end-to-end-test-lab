#!/usr/bin/env bash
# Build a new HAOS template, which lab-session clones the HAOS VMs of sessions from: the official
# HAOS image for KVM, onboarded with the owner `lab` and with the Music Assistant dev app installed
# by setup-haos.py. The owner's password, kept across rebuilds, and a long-lived access token go
# to SECRETS, readable by `lab` only. New clones come from the newest template; an older one goes
# once no clone uses it. refresh-haos-template.sh keeps the template up to date every night, with
# the same token; build anew only to start over.
# The bench config, /etc/lab/bench.env, gives the lab network the VM is on, with an address from
# the network's DHCP, LAB_HAOS_MEMORY, its memory in MB (default 4096), and LAB_HAOS_ESPHOME, the
# ESPHome devices its Home Assistant adds (by address or hostname, none by default). Each of those
# gets an encryption key from lab-esphome in lab-control, saved in SECRETS and kept across
# rebuilds, and lab-control's keepalive connects to it. HAOS_VERSION picks the HAOS release
# (default the current stable one), LAB_CONTROL the lab-control container (default 100).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lab-session
. "$HERE/lab-session"
read_bench
SECRETS=/srv/lab/secrets
LAB_CONTROL="${LAB_CONTROL:-100}"
# one build or refresh of the HAOS template at a time
exec 9>/run/lock/lab-haos-template.lock
flock -n 9 || { echo "a HAOS template build or refresh runs already" >&2; exit 1; }
# `lab` (uid 1000) as the unprivileged containers map it
LAB_UID=101000
RELEASES=https://github.com/home-assistant/operating-system/releases/download

# Write stdin to the file $1 in SECRETS, which only `lab` can read.
secret() {
  local tmp
  tmp=$(mktemp "$SECRETS/.$1.XXXXXX")
  cat > "$tmp"
  chown "$LAB_UID:$LAB_UID" "$tmp"
  mv "$tmp" "$SECRETS/$1"
}

python3 -c 'import websocket' 2>/dev/null \
  || DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-websocket >/dev/null
version="${HAOS_VERSION:-$(curl -fsSL https://version.home-assistant.io/stable.json \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["hassos"]["ova"])')}"
[[ "$version" =~ ^[0-9]+\.[0-9]+(\.rc[0-9]+)?$ ]] \
  || { echo "bad HAOS version $version" >&2; exit 1; }

install -d -m 700 -o "$LAB_UID" -g "$LAB_UID" "$SECRETS"
# each ESPHome device's key, saved before the device gets it; then the keepalive connects to it
read -r -a esphome <<<"$LAB_HAOS_ESPHOME"
devices=()
for host in "${esphome[@]}"; do
  pct exec "$LAB_CONTROL" -- runuser -u lab -- env LAB_CONFIG=/srv/lab/lab.toml \
    /opt/lab/.venv/bin/lab-esphome provision "$host"
  devices+=("$host" "$SECRETS/esphome-$host.key")
done
((${#esphome[@]} == 0)) || pct exec "$LAB_CONTROL" -- systemctl restart lab-esphome

vmid=$(haos_template_id)

work=$(mktemp -d /var/tmp/haos-template.XXXXXX)
created=0
# a build that does not finish goes, with the memory it holds
cleanup() {
  local conf="/etc/pve/qemu-server/$vmid.conf"
  rm -rf "$work"
  if ((created)) && [ -e "$conf" ] && ! grep -qs '^template: 1' "$conf"; then
    qm stop "$vmid" >/dev/null 2>&1 || true
    qm destroy "$vmid" --purge >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

image="$work/haos_ova-$version.qcow2"
curl -fsSL -o "$image.xz" "$RELEASES/$version/haos_ova-$version.qcow2.xz"
xz -d "$image.xz"
# the host's CPU: without --cpu, qm makes it a kvm64, which lacks the x86-64-v2 that MA needs
qm create "$vmid" --name "$(haos_template_name)" --ostype l26 --machine q35 --bios ovmf \
  --efidisk0 local-lvm:1,efitype=4m,pre-enrolled-keys=0 --scsihw virtio-scsi-single \
  --scsi0 "local-lvm:0,import-from=$image,discard=on,ssd=1" --boot order=scsi0 \
  --cpu host --cores 2 --memory "$LAB_HAOS_MEMORY" --agent enabled=1 \
  --net0 "virtio,bridge=$LAB_BRIDGE${LAB_VLAN:+,tag=$LAB_VLAN}" --onboot 0 --tags lab-v2 >/dev/null
created=1
rm -f "$image"
qm start "$vmid"
echo "HAOS $version boots as VM $vmid"

ip=""
for _ in $(seq 120); do
  ip=$(vm_address "$vmid")
  [ -n "$ip" ] && break
  sleep 5
done
[ -n "$ip" ] || { echo "VM $vmid got no address on the lab network" >&2; exit 1; }
echo "at $ip; setting it up"
[ -s "$SECRETS/haos-password" ] \
  || head -c 24 /dev/urandom | base64 | tr -d '/+=' | secret haos-password
token=$(python3 -I "$HERE/setup-haos.py" "$ip" "$SECRETS/haos-password" "${devices[@]}")

qm shutdown "$vmid" --timeout 300
qm set "$vmid" --tags lab-v2,haos-template >/dev/null
qm template "$vmid"
# the token goes with the template sessions clone: the older one, with the older token, stays that
if ! haos_template_is_newest "$vmid"; then
  qm destroy "$vmid" --purge >/dev/null
  echo "HAOS template $vmid does not sort as the newest by its name; removed it, kept the others" >&2
  exit 1
fi
printf '%s\n' "$token" | secret haos-token
echo "HAOS template $vmid ready, HAOS $version"
retire_haos_templates
