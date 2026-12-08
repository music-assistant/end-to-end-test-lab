#!/usr/bin/env bash
# Create lab-chores, the bench's standing container for the chores that need Docker: `lab gc` and
# the Soloist canary, on their v1 timers. It is set up like a session container, with the shared
# volume, and leases from labd like any run outside a session. Its address is LAB_CHORES_IP in the
# bench config, /etc/lab/bench.env.
# Usage: setup-chores.sh <ctid> <authorized_keys file>
set -euo pipefail

CTID="$1"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=/dev/null
. /etc/lab/bench.env
LAB_HOSTNAME=lab-chores "$HERE/setup-session.sh" "$CTID" "$LAB_CHORES_IP" "$2"
pct set "$CTID" --onboot 1 --tags lab-v2,lab-chores

# the v1 units, with a session's paths
for unit in lab-gc.service lab-gc.timer lab-soloist-canary.service lab-soloist-canary.timer; do
  sed -e 's|/srv/lab/src/.venv|/opt/lab/.venv|g' -e 's|/srv/lab/src/config/lab.toml|/srv/lab/lab.toml|g' \
    "$HERE/../$unit" | pct exec "$CTID" -- bash -c "cat > /etc/systemd/system/$unit"
done
pct exec "$CTID" -- systemctl daemon-reload
pct exec "$CTID" -- systemctl enable -q --now lab-gc.timer lab-soloist-canary.timer
echo "lab-chores $CTID ready"
