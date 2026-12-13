#!/usr/bin/env bash
# One-shot check that the intervention channel really delivers.
#   HERMES_SSH=me@vps ./scripts/notify-test.sh     (or HERMES_TARGET=photon locally)
set -euo pipefail
command -v hermes >/dev/null || { echo "hermes CLI not on PATH" >&2; exit 2; }
ARGV=()
if [ -n "${HERMES_SSH:-}" ]; then ARGV=(ssh -o BatchMode=yes -o ConnectTimeout=8 "$HERMES_SSH"); fi
"${ARGV[@]}" hermes send -t "${HERMES_TARGET:-photon}" -s "apply-agent test" --quiet <<'MSG'
If you can read this, intervention notifications work. Nothing to do.
MSG
echo "delivered via ${HERMES_SSH:-local} -> ${HERMES_TARGET:-photon}"
