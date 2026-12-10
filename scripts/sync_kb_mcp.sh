#!/usr/bin/env bash
# Reconcile one MCP server per knowledge-base instance.
#
# The application cannot talk to systemd: it writes a spec file per instance
# into instances/ and this script — triggered by a path unit — starts or stops
# the matching templated unit. Idempotent: safe to run at any time.
set -euo pipefail

DIR="${KB_INSTANCES_DIR:-/home/edouard/parcimonie/metamorph/instances}"
mkdir -p "$DIR"

systemctl --user daemon-reload || true

declare -A wanted=()
for spec in "$DIR"/*.env; do
  [ -e "$spec" ] || continue
  slug="$(basename "$spec" .env)"
  wanted["$slug"]=1
  if ! systemctl --user is-active --quiet "metamorph-kb-mcp@${slug}.service"; then
    systemctl --user start "metamorph-kb-mcp@${slug}.service" || true
  fi
done

while read -r unit; do
  [ -n "$unit" ] || continue
  slug="${unit#metamorph-kb-mcp@}"
  slug="${slug%.service}"
  if [ -z "${wanted[$slug]:-}" ]; then
    systemctl --user stop "$unit" || true
  fi
done < <(systemctl --user list-units --all --plain --no-legend 'metamorph-kb-mcp@*.service' 2>/dev/null | awk '{print $1}')
