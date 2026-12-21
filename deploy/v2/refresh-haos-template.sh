#!/usr/bin/env bash
# Bring the newest HAOS template up to date: a full clone of it boots on the lab network, takes the
# updates Supervisor offers for itself, Home Assistant Core, HAOS and the MA dev app (through
# setup-haos.py --update) and becomes the newest template. The owner, its password and its token
# in SECRETS stay, so clones of the older template keep working; that template goes once no clone
# uses it. With nothing to update the clone goes and the template stays; older unused ones go
# either way. A bench without a HAOS template has nothing to refresh. The lab-haos-template timer
# runs this every night, after the dev app's nightly; make-haos-template.sh builds a template
# anew, with a new token.
# The bench config, /etc/lab/bench.env, gives the lab network and LAB_HAOS_MEMORY, as for the build.
# The template records in its description the versions it was made with; one from
# make-haos-template.sh has none, so its first refresh makes a new template either way.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source-path=SCRIPTDIR source=lab-session
. "$HERE/lab-session"
read_bench
SECRETS=/srv/lab/secrets
# room left for the bench besides the refresh's VM: the budget holds one HAOS VM next to sessions,
# and a session's HAOS clone may be up
HEADROOM_MB=2048
# one build or refresh of the HAOS template at a time
exec 9>/run/lock/lab-haos-template.lock
flock -n 9 || { echo "a HAOS template build or refresh runs already" >&2; exit 1; }

template=$(haos_templates | tail -1)
if [ -z "$template" ]; then
  echo "no HAOS template to refresh"
  exit 0
fi
[ -s "$SECRETS/haos-token" ] \
  || { echo "no $SECRETS/haos-token for HAOS template $template" >&2; exit 1; }
python3 -c 'import websocket' 2>/dev/null \
  || DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-websocket >/dev/null
need=$((LAB_HAOS_MEMORY + HEADROOM_MB))
free=$(awk '/^MemAvailable:/ { print int($2 / 1024) }' /proc/meminfo)
if ((free < need)); then
  echo "$free MB free, under the $need MB a refresh needs; the next night tries again"
  exit 0
fi

vmid=$(haos_template_id)

created=0
# a refresh that does not finish, or finds nothing to update, goes, with the memory it holds
cleanup() {
  local conf="/etc/pve/qemu-server/$vmid.conf"
  if ((created)) && [ -e "$conf" ] && ! grep -qs '^template: 1' "$conf"; then
    qm stop "$vmid" >/dev/null 2>&1 || true
    qm destroy "$vmid" --purge >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT

# a full clone: a template from a linked one would keep the older template for good
qm clone "$template" "$vmid" --full --name "$(haos_template_name)" >/dev/null
created=1
qm set "$vmid" --memory "$LAB_HAOS_MEMORY" \
  --net0 "virtio,bridge=$LAB_BRIDGE${LAB_VLAN:+,tag=$LAB_VLAN}" --onboot 0 --tags lab-v2 >/dev/null
qm start "$vmid"
echo "HAOS template $template boots as VM $vmid"

ip=""
for _ in $(seq 120); do
  ip=$(vm_address "$vmid")
  [ -n "$ip" ] && break
  sleep 5
done
[ -n "$ip" ] || { echo "VM $vmid got no address on the lab network" >&2; exit 1; }
echo "at $ip; updating it"
versions=$(python3 -I "$HERE/setup-haos.py" --update "$ip" "$SECRETS/haos-token")
now_with="${versions//$'\n'/, }"
made_with=$(qm config "$template" | sed -n 's/^description: //p')
if [ "$now_with" = "$made_with" ]; then
  echo "HAOS template $template is up to date: $now_with"
  retire_haos_templates
  exit 0
fi

qm shutdown "$vmid" --timeout 300
qm set "$vmid" --tags lab-v2,haos-template --description "$now_with" >/dev/null
qm template "$vmid"
echo "HAOS template $vmid ready, from $template"
echo "  was: ${made_with:-not recorded}"
echo "  now: $now_with"
# the older templates go only for one that sorts as the newest
if [ "$(haos_templates | tail -1)" != "$vmid" ]; then
  echo "HAOS template $vmid does not sort as the newest by its name; kept the others" >&2
  exit 1
fi
retire_haos_templates
