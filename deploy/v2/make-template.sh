#!/usr/bin/env bash
# Turn a container made by setup-session.sh into the newest session template, which lab-session
# clones new sessions from.
# Usage: make-template.sh <ctid>
set -euo pipefail

CTID="$1"
pct shutdown "$CTID" --timeout 60
# Proxmox does not clone bind mounts: lab-session gives each clone the shared volume
pct set "$CTID" --delete mp0 --tags lab-v2,session-template
pct template "$CTID"
echo "session template $CTID ready"
