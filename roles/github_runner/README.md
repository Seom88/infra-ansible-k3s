# github_runner

Deploys the `containers/gh-runner/` podman-compose stack (tailscale sidecar +
GitHub Actions runner) on a dedicated tailnet node. The play
`plays/github_runner.yml` targets the `ci` group.

Prerequisites:

1. List the runner host under a `ci` group in `inventory/hosts.yml`.
2. Set `github_runner_enabled: true` and provide `github_runner_ts_authkey` +
   `github_runner_token` from the vault (`inventory/group_vars/ci/vault.yml`).

The role templates `.env` (0600, `no_log`) and `compose.yaml`, copies the
runner build context, installs a systemd unit, and starts the stack with
`podman-compose up -d`. Manual reference and tailnet prerequisites:
`containers/gh-runner/README.md`.
