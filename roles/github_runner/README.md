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

**Security note.** This runner is privileged: it shares the Tailscale sidecar's
netns, `tag:cicd` may SSH to `tag:node` as `alpha`, and `alpha` has passwordless
sudo on the k3s host. Any workflow step that runs here is effectively root on
that host, and `pull_request` runs the PR's own workflow file — so a fork can
add a job with `runs-on: [self-hosted, homelab]`. Required outside this repo:
approval for fork PR workflows, a protected `main`, and a `production`
environment with reviewers for `ci.yml`'s deploy job. The persistent `runner`
container means state survives between jobs: `.runner`/`.credentials*` are kept
on their own `runner-state` volume (not the job workspace), `sudo` inside the
container is blocked with `no-new-privileges`, and `ci.yml` rebuilds `.venv` and
the collections from scratch on every deploy. An ephemeral runner is still the
only real isolation.

## Updating the runner image

Renovate bumps the `FROM` tag in `containers/gh-runner/runner/Dockerfile`, but
the running container only picks it up when the role is applied:

```bash
ansible-playbook plays/github_runner.yml --limit aleph
```

`site.yml` intentionally excludes this play: its `podman-compose down` would
kill the runner executing the deploy job. Registration survives (`.runner` and
`.credentials*` live on the `runner-state` volume), so the vault's
`RUNNER_TOKEN` is only needed if that volume is lost. Details in
`docs/runbook.md` → "Updating the runner image".
