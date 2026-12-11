#!/usr/bin/env bash
# Build a new session template from LAB_REF (default main), with OS updates and the current
# images, then drop the older templates. The lab-template timer runs this every night; new
# sessions clone the newest template.
# Templates take container ids from 1000 up; meanwhile the build container runs at LAB_BUILD_IP
# from the bench config, /etc/lab/bench.env.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
. /etc/lab/bench.env

templates() {
  # a bench without a template yet finds none, which pipefail would turn into a failure
  grep -ls '^tags:.*session-template' /etc/pve/lxc/*.conf | xargs -r grep -l '^template: 1' \
    | xargs -rn1 basename | sed 's/\.conf$//' | sort -n || true
}

last=$(templates | tail -1)
ctid=$(( ${last:-0} >= 1000 ? last + 1 : 1000 ))
while pct status "$ctid" >/dev/null 2>&1; do ctid=$((ctid + 1)); done

# the owner's keys only: the host's own list also holds the scheduler's forced-command key
keys=$(mktemp)
trap 'rm -f "$keys"' EXIT
grep -v '^command=' /root/.ssh/authorized_keys > "$keys"

"$HERE/setup-session.sh" "$ctid" "$LAB_BUILD_IP" "$keys"
"$HERE/make-template.sh" "$ctid"

# on LVM-thin a linked clone does not depend on its template, so running sessions keep theirs;
# a destroy that Proxmox refuses leaves the template for the next night
for old in $(templates); do
  [ "$old" = "$ctid" ] && continue
  if pct destroy "$old" >/dev/null 2>&1; then echo "removed template $old"; fi
done
