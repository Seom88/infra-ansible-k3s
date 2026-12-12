#!/bin/sh
# Register the runner (idempotent: --replace re-registers if URL/token/name
# changed), then serve jobs. No SSH keys: the tailnet sidecar provides the
# transport and Tailscale SSH authenticates to the k3s nodes.
set -eu
cd /home/runner

# First start: register (needs RUNNER_TOKEN). Restarts: reuse the stored
# registration state, no re-registration (token in .env is one-time).
# `podman-compose up -d --build` recreates the container when the image
# changes, wiping the container filesystem — so persist `.runner`,
# `.credentials`, and `.credentials_rsaparams` on the runner-state volume.
#
# The state lives OUTSIDE _work on purpose: _work is the job workspace volume,
# so anything stored there is readable by every workflow step. This is not a
# security boundary (same uid) — it only keeps the registration material out of
# the path jobs and artifacts traverse. The real fix is an ephemeral runner.
STATE_FILES=".runner .credentials .credentials_rsaparams"
STATE_DIR=/home/runner/.runner-state
mkdir -p "${STATE_DIR}"
chmod 700 "${STATE_DIR}"

# One-time migration from the old location (_work/.runner etc.).
for f in ${STATE_FILES}; do
  if [ ! -f "${STATE_DIR}/${f}" ] && [ -f "_work/${f}" ]; then
    mv -f "_work/${f}" "${STATE_DIR}/${f}"
  fi
done

# Restore the registration into the (recreated) container filesystem.
for f in ${STATE_FILES}; do
  if [ ! -f "${f}" ] && [ -f "${STATE_DIR}/${f}" ]; then
    cp -f "${STATE_DIR}/${f}" "${f}"
    chmod 600 "${f}"
  fi
done

needs_config=false
for f in ${STATE_FILES}; do
  [ -f "/home/runner/${f}" ] || needs_config=true
done

if [ "${needs_config}" = "true" ]; then
  rm -f ${STATE_FILES}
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
for f in ${STATE_FILES}; do
  cp -f "${f}" "${STATE_DIR}/${f}"
  chmod 600 "${STATE_DIR}/${f}"
done

# The registration token (and the runner coordinates) are only needed by
# config.sh. Drop them so the job processes started by run.sh cannot read them
# from their inherited environment.
unset RUNNER_TOKEN RUNNER_URL RUNNER_NAME RUNNER_LABELS

# run.sh returns 0 even after a fatal listener error (a runtime crash logs
# "Exiting with unknown error code: 139" and still exits 0), so `restart:
# on-failure` never fires and the runner stays offline. Supervise it here:
# retry fast crashes with a bounded counter, then stop (exit 0) so the
# container is visibly down instead of spinning forever.
attempt=0
while true; do
  started=$(date +%s)
  ./run.sh || true
  ended=$(date +%s)
  if [ $((ended - started)) -lt 60 ]; then
    attempt=$((attempt + 1))
  else
    attempt=0
  fi
  if [ "${attempt}" -ge 5 ]; then
    echo "runner keeps crashing within 60s of start (5 times); giving up." >&2
    echo "Check 'podman logs gh-runner_runner_1' and restart the service." >&2
    exit 0
  fi
  echo "runner exited after $((ended - started))s; retrying in 15s (${attempt}/5)" >&2
  sleep 15
done
