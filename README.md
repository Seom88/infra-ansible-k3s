# infra-ansible-k3s

![Ansible](https://img.shields.io/badge/Ansible-%E2%89%A52.19-EE0000?logo=ansible&logoColor=white)
![k3s](https://img.shields.io/badge/k3s-v1.36.5%2Bk3s1-FFC619?logo=k3s&logoColor=black)
![Cilium](https://img.shields.io/badge/Cilium-1.20.5-FBB919?logo=cilium&logoColor=black)
![Argo CD](https://img.shields.io/badge/Argo%20CD-chart%2010.20.6-EF7B4D?logo=argo&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)

**Build a small, production-shaped Kubernetes cluster from a clean AlmaLinux 9/10 or
Debian 13 host with one `ansible-playbook` run — kube-proxy-free networking with Cilium,
GitOps from day zero with Argo CD, storage prerequisites for Longhorn, and hybrid edge
access over Tailscale.**

This repository is the whole story: the playbooks that build the cluster, the Helm values
that define it, and — in [`docs/`](docs/) — the *why* behind every non-obvious decision.

---

## Why this exists

Rebuilding a homelab or edge cluster by hand is where drift starts: copy-pasted flags, a
flannel plugin nobody chose on purpose, a token someone pasted into a chat, firewall holes
"temporary" since 2023. The upstream [k3s-ansible](https://github.com/k3s-io/k3s-ansible)
kickstart is solid, but it ships defaults this cluster does not want:

| Upstream default | This repo's answer | Why |
| --- | --- | --- |
| flannel + kube-proxy | **Cilium** with `kubeProxyReplacement` | One dataplane for routing, policy, load-balancing and observability; no iptables churn |
| Network policies enabled via kube-proxy | Cilium L7-aware policies + explicit `CiliumNetworkPolicy` | Strict default-deny that still lets Tailscale and the apiserver through |
| Traefik | Disabled; **Gateway API** via Cilium | Standard `GatewayClass`/`Gateway` instead of a vendor ingress |
| Token ceremony between server and agents | **No token handling at all** | k3s generates and propagates it; nothing secret in git or shell history |
| Script-y Helm installs | **values-driven `kubernetes.core.helm`** with pinned `helm-diff` | Idempotent runs — `changed_when` is honest, re-runs converge |

Everything here is idempotent by design: run it twice, get the same cluster and a truthful
"changed" report the second time.

## Architecture at a glance

```mermaid
flowchart LR
    subgraph Control["Ansible control node"]
        CLI["ansible-playbook site.yml"]
    end

    subgraph Node["AlmaLinux 9/10 or Debian 13 node (k3s-01)"]
        direction TB
        K3S["k3s server<br/>cluster-init · secrets-encryption"]
        CIL["Cilium 1.20.5<br/>kube-proxy replacement · Gateway API · Hubble"]
        ARGO["Argo CD 10.20.6<br/>HA values · CiliumNetworkPolicies"]
        LH["Longhorn prereqs<br/>iscsi · dm_crypt · /mnt/data"]
        COCK["Cockpit + libvirt<br/>port 9090 · own firewall rule"]
    end

    EDGE["Tailscale<br/>tailnet edge access"] -->|tailscale0 trusted by interface| Node
    GW["Cilium Gateway<br/>my-cluster"] -->|"HTTPS /argocd"| ARGO
    GIT["Git repository"] -->|GitOps| ARGO

    CLI -->|SSH, become, pipelining| Node
    K3S --- CIL
    CIL --- ARGO
    K3S --- LH
    Node --- COCK
```

**The stack in one line:** k3s (server + agents) → Cilium (networking, policy, Gateway
API, Hubble) → Argo CD (GitOps) → Longhorn storage layer (prerequisites managed here,
the Helm release itself is GitOps-managed).

## What's inside

```
site.yml                  # 7 imports: preflight → base → desktop → k3s → virtualization → nas → power
plays/                    # one play per function: preflight.yml, base.yml, desktop.yml, k3s.yml,
                          # virtualization.yml, nas.yml, power.yml
inventory/hosts.yml       # server/agent groups, hypervisors, desktop, Tailscale-backed ansible_host
inventory/group_vars/     # site/cluster policy: all/00-defaults.yml, 10-k3s.yml,
                          # 20-tailscale.yml, server.yml, desktop.yml, nas/
inventory/host_vars/      # per-node hardware/site data: k3s-01.yml
values/                   # single source of truth for both Helm charts
  cilium/values.yaml      # + values-dev.yaml overlay reference
  argocd/values.yaml      # + values-dev.yaml single-node overlay
roles/
  base/                   # EL9/10 + Debian 13 baseline: packages, firewall, GRUB, kdump
  tpm_unlock/             # Debian 13 opt-in TPM2 unlock of the root LUKS2 volume via dracut
  desktop/                # Debian 13 GNOME TV desktop: GDM autologin (seom), dconf TV settings, GSConnect ports, Flatpak/Bazaar
  k3s_prereqs/            # k3s payload: Helm + helm-diff, socat, EL kernel-modules-extra, k3s firewall
  kernel_modules/         # br_netfilter, overlay, sysctls, reboot-required detection
  cockpit/                # Cockpit on EL9/10 + Debian 13, libvirt, pool, own 9090 firewall rule
  cilium/                 # Gateway API CRDs → Cilium chart → accept_local fix
  longhorn_prereqs/       # iscsi/dm_crypt modules, filesystem assert, fail-loud checks
  argocd/                 # Argo CD chart, Lua health checks, CiliumNetworkPolicies
  scheduled_shutdown/     # nightly actions: k3s-stop 20:00 + poweroff 00:00 America/Bogota; power-on stays in BIOS
```

Firewall is per-role on purpose: `base` owns only the common rules (daemon,
Tailscale, masquerade); `k3s_prereqs`, `cockpit` and `desktop` open exactly what they
need — a future docker-only node gets `base` and zero k3s packages.

Roles with OS-specific logic keep a deliberate split: `roles/<role>/defaults/` is the
public, distro-neutral API you can override from inventory, while
`roles/<role>/vars/<os_family>.yml` holds implementation details (package names,
repositories, GRUB paths) loaded with `include_vars`. The latter outranks inventory by
design. Both `RedHat.yml` (EL9/10) and `Debian.yml` (Debian 13) ship for every role
with OS-specific logic: `base`, `k3s_prereqs`, `longhorn_prereqs`, `cockpit`, `rustfs`.
`tpm_unlock` and `desktop` are Debian 13 only and ship only `vars/Debian.yml`.

Debian hosts are installed with `APT::Install-Recommends "false"` and
`APT::Install-Suggests "false"` (`roles/base` writes
`/etc/apt/apt.conf.d/99norecommends` before the first package transaction), so every
optional component this stack needs is listed explicitly in `vars/Debian.yml`.

Each role is small, defaults-driven, and fail-loud: missing prerequisites assert with an
actionable message instead of letting the cluster come up half-broken. Full role reference
in [`docs/roles.md`](docs/roles.md); inventory layers and the platform contract are in
[`docs/inventory.md`](docs/inventory.md).

## Quickstart

**Requirements:** an Ansible control node with `ansible-core >= 2.19` and a clean
AlmaLinux 9/10 or **Debian 13 (trixie)** host you can reach over SSH. The
supported-platform contract is `base_supported_platforms` in
[`docs/inventory.md`](docs/inventory.md); it lists `RedHat` 9/10 and `Debian` 13.
The Debian host needs an `ansible` user with sudo, `python3`, and a working
network; `base` installs `python3-apt` itself when a minimal image omits it.
**Install Tailscale and join the tailnet before the first run**: `base` asserts
`/usr/bin/tailscale` is present and running, and trusts the `tailscale0`
interface. If you reimage the node, its Tailscale IP may change — update
`ansible_host` in `inventory/hosts.yml` (and any `k8sServiceHost` value in the
Cilium values) to match.

For a Debian install, the **netinst** image is the right choice: it produces a
minimal system with no desktop and no snap, and the desktop can be added later
without pulling the Ubuntu stack. Use the `non-free-firmware` variant if the
hardware needs Wi-Fi/GPU firmware. During partitioning, keep `/` small and give
`/mnt/data` (Longhorn) and `/home` (RustFS) their own ext4/xfs filesystems — the
RustFS role refuses to write into `/`. The netinst image does **not** install
`openssh-server` unless you tick "SSH server" in tasksel; do that, and make sure
the `ansible` user is in the `sudo` group.

```bash
ansible-galaxy collection install -r requirements.yml   # k3s-orchestration pinned at tag 1.3.0
$EDITOR inventory/hosts.yml                              # point ansible_host at your node
ansible-playbook site.yml --syntax-check                 # sanity before the real run
ansible-playbook site.yml                                # baseline → k3s → Cilium → GitOps
```

Useful checks:

```bash
ansible-lint                                             # production profile (configured in .ansible-lint)
ansible-playbook site.yml --check --diff                 # see what would change
```

Idempotency is a feature, not an accident — the second run should report almost nothing
changed. The playbook reboots nothing by itself; when kernel modules are missing for the
running kernel, roles **report** `reboot required` and stop short of silently continuing.
The scheduled stop is `roles/scheduled_shutdown`: `site.yml` arms a nightly
20:00 `America/Bogota` k3s-stop and a 00:00 `America/Bogota` power-off, and the
node is brought back out of band from BIOS.

## Design decisions

The short version of the arguments behind the architecture (longer reasoning lives in
[`docs/architecture.md`](docs/architecture.md)):

| Decision | Trade-off I accepted | Why it wins here |
| --- | --- | --- |
| Cilium over flannel/kube-proxy | Another moving part; `k8sServiceHost` must be a routable node IP, not `127.0.0.1` | Single dataplane, Gateway API, Hubble UI, L7 policy — and one upstream workaround (`accept_local`) instead of three plugins |
| `flannel-backend: none` + `disable-kube-proxy: true` | No built-in fallback path | Two overlays fighting over packets is a debugging nightmare; Cilium owns L3 |
| Gateway API CRDs applied **before** the chart, `--force-conflicts` | An extra pre-step | Cilium's `gatewayAPI.enabled` fails on missing CRDs; server-side apply keeps re-runs convergent |
| Tailscale trusted **by interface** (`tailscale0`), not by whole `100.64.0.0/10` | Trust lives at the interface level | Tailnet IPs churn; the interface identity does not. Pod CIDRs stay as sources because `lxc*` interfaces are ephemeral |
| No token ceremony | Relies on k3s internal token handling | k3s already generates and propagates tokens; hand-carrying them leaked secrets into shells and git |
| Helm via `kubernetes.core.helm` + pinned `helm-diff` `3.15.16` | Pin to maintain | Without the pinned plugin, upstream drift breaks idempotent `changed_when` detection |
| NetworkPolicies **on** for Argo CD + explicit `CiliumNetworkPolicy` allows | More YAML | Cilium runs strict mode by default — implicit deny would silently cut Tailscale access to the UI |
| `server.insecure: true` behind the Cilium Gateway | TLS terminates at the Gateway | Matches Tailscale HTTPS (`https://…ts.net/argocd/`); no cert rotation inside the cluster |
| Cockpit installed by this repo | Extra packages on the hypervisor | Portable across EL9/10 and Debian 13 (trixie) — Debian does not ship Cockpit in any cloud image, so asserting fails on a bare Debian; the role installs `cockpit` + `cockpit-machines` (plus `cockpit-storaged` + `cockpit-packagekit` on Debian, which are only Recommends of the metapackage) |
| Fail-loud asserts everywhere (`lsmod`, `findmnt`, sockets, kubeconfig) | Playbook stops instead of continuing | A half-configured node is worse than a clear error naming the fix |

## Documentation

| Doc | What it answers |
| --- | --- |
| [`docs/architecture.md`](docs/architecture.md) | Topology, network planes, GitOps model, the decision log with trade-offs |
| [`docs/inventory.md`](docs/inventory.md) | Groups, variable precedence, `group_vars` vs `host_vars` vs defaults, platform contract |
| [`docs/roles.md`](docs/roles.md) | Every role: inputs, tasks, asserts, outputs |
| [`docs/runbook.md`](docs/runbook.md) | Day-2: re-runs, upgrades, common failures, verification commands |

## Status

This repo is **living**: versions are pinned deliberately, decisions are recorded in the
commit history and in `docs/`, and overlays (`values-dev.yaml`) show the single-node
profile next to the HA profile. CI runs `ansible-lint` + `ansible-playbook --syntax-check`
and offline `pytest` + `yamllint` checks on every push and pull request; the deploy job
also runs `plays/verify.yml` after applying `site.yml` to confirm the node converged.
A weekly scheduled workflow (`.github/workflows/idempotency.yml`) re-runs `site.yml`
twice and reports any second-run `changed` as a warning; setting the repository
variable `IDEMPOTENCY_STRICT=true` turns that warning into a failure. A `molecule`
CI job additionally applies container-friendly roles (starting with
`scheduled_shutdown`) inside a disposable systemd container and asserts the result
— see "Molecule role tests" in [`docs/runbook.md`](docs/runbook.md). Renovate keeps
collections, charts, and CI actions up to date — the rest of the verification story
(idempotent re-runs) is documented in the runbook.

## License

[MIT](LICENSE) © 2026 Seom88
