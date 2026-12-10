#!/usr/bin/env bash
# Probe the substrate server's /healthz and fail closed.
# No bearer needed (/healthz is the open monitoring route); no secret is read or printed.
# Exit 0 only on HTTP 200; anything else (non-200, refusal, timeout) exits 1.
set -euo pipefail

BASE_URL="${SUBSTRATE_URL:-http://127.0.0.1:7410}"
HEALTH_URL="${BASE_URL%/}/healthz"

if ! command -v curl >/dev/null 2>&1; then
  printf 'substrate-healthcheck: FAIL: curl is not installed; cannot probe %s\n' "$HEALTH_URL" >&2
  exit 1
fi

code="$(curl -s -m 10 -o /dev/null -w '%{http_code}' "$HEALTH_URL" 2>/dev/null || true)"
if [ -z "$code" ] || [ "$code" = "000" ]; then
  printf 'substrate-healthcheck: FAIL: no response from %s (server not listening or unreachable)\n' "$HEALTH_URL" >&2
  exit 1
fi

if [ "$code" = "200" ]; then
  printf 'substrate-healthcheck: OK: %s answered 200\n' "$HEALTH_URL"
  exit 0
fi

printf 'substrate-healthcheck: FAIL: %s answered %s (expected 200; server is unhealthy or refusing)\n' "$HEALTH_URL" "$code" >&2
exit 1
