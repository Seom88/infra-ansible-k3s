#!/bin/sh
# Register the runner (idempotent: --replace re-registers if URL/token/name
# changed), then serve jobs. No SSH keys: the tailnet sidecar provides the
# transport and Tailscale SSH authenticates to the k3s nodes.
set -eu
cd /home/runner

# First start: register (needs RUNNER_TOKEN). Restarts: reuse the stored
# .runner token, no re-registration (token in .env is one-time).
# `podman-compose up -d --build` recreates the container when the image
# changes, wiping the container filesystem — so persist `.runner` on the
# runner-work volume and restore it before registering.
if [ ! -f .runner ] && [ -f _work/.runner ]; then
  cp _work/.runner .runner
fi
if [ ! -f /home/runner/.runner ]; then
  ./config.sh \
    --url "${RUNNER_URL}" \
    --token "${RUNNER_TOKEN}" \
    --name "${RUNNER_NAME}" \
    --labels "${RUNNER_LABELS}" \
    --work "_work" \
    --unattended \
    --replace || {
    # Bad/expired token or an out-of-date runner version fails registration
    # here. Exit 0 so the on-failure restart policy does not loop forever;
    # the fix is a fresh RUNNER_TOKEN in the vault plus a playbook re-run.
    echo "config.sh failed — refresh RUNNER_TOKEN in vault and re-run the playbook" >&2
    exit 0
  }
fi
# Persist for the next recreate (no-op when already in sync).
cp -f .runner _work/.runner

exec ./run.sh