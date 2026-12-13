#!/bin/sh
# A bind-mounted private key keeps its host mode (0644), which ssh rejects, so
# copy it to a private path first and point the notifier at that.
set -eu
if [ -n "${HERMES_SSH_KEY_FILE:-}" ] && [ -f "${HERMES_SSH_KEY_FILE}" ]; then
    mkdir -p /tmp/ssh
    cp "${HERMES_SSH_KEY_FILE}" /tmp/ssh/id
    chmod 600 /tmp/ssh/id
    export HERMES_SSH_KEY=/tmp/ssh/id
fi
exec "$@"
