# gh-runner node

A dedicated tailnet node that runs the GitHub Actions self-hosted runner. It is
**not** part of the k3s cluster: it joins the tailnet as its own node via a
Tailscale sidecar and reaches the k3s nodes over the tailnet. CI (`ci.yml`)
dispatches the `deploy` job here on pushes to `main`.

## Why a sidecar + Tailscale SSH

- The runner needs to reach `k3s-01` (tailnet-only) **and** GitHub (public).
  The `runner` container shares the `tailscale` sidecar's network namespace
  (`network_mode: service:tailscale`), so it gets both: tailnet via `tailscale0`,
  public via the host's default route.
- Auth to the k3s nodes is **Tailscale SSH** — no SSH keys are mounted or
  managed. The sidecar's tailnet identity authenticates; `ansible.cfg` already
  sets `StrictHostKeyChecking=no` so Tailscale's host keys are absorbed.

## Prerequisites (outside this repo)

1. **Tailscale SSH enabled on `k3s-01`** (`tailscale set --ssh` or
   `ssh.enableTailscale` in its tailscale config).
2. **Tailnet ACL + SSH rule**: runner advertises `tag:cicd`; `k3s-01` is tagged
   `tag:node`; add an `ssh` rule `tag:cicd → tag:node` users `alpha` (the
   default ACL `tag:cicd → tag:node:*` covers the network path, but Tailscale
   SSH needs its own `ssh` accept rule). Narrow the `acls` entry to `:22` —
   the runner only needs SSH, and a compromised job inherits the whole node
   otherwise.
3. **`alpha` has NOPASSWD sudo** on `k3s-01` (`become=True`).
4. Secrets in vault: `TS_AUTHKEY`, `RUNNER_TOKEN` (the `github_runner` role
   templates `.env` from them; `.env` is gitignored).

## Deploy

Via the `github_runner` role (idempotent, secrets from vault):

```bash
ansible-playbook plays/github_runner.yml   # or included from site.yml
```

Manually:

```bash
cp .env.example .env   # fill TS_AUTHKEY + RUNNER_TOKEN
podman-compose up -d --build
```

The runner image (`runner/Dockerfile`) is built FROM the official
`ghcr.io/actions/actions-runner` base (Ubuntu 22.04 with the .NET 8 runtime and
ICU baked in — no libicu fixup needed; the `runner` user uid 1001 and the
runner binaries come preinstalled). Renovate's docker manager bumps the tag.
The image layers `openssh-client` (Tailscale SSH transport) and `python3`/`pip`;
Ansible is **not** baked in — CI provisions it per job from
`requirements-ci.txt` via `actions/setup-python` (see `ci.yml`).

The runner appears under **Settings → Actions → Runners** with label `homelab`.
`ci.yml`'s `deploy` job (`runs-on: [self-hosted, homelab]`) runs
`ansible-playbook site.yml` on pushes to `main`.

## Nightly power-off caveat

If this node lives on `k3s-01`, it shares the 22:00 power-off: jobs pushed while
off queue and run when the node boots (GitHub cancels a queued job after 24 h).
Prefer an always-on box.
