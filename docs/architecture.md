# Architecture

How the cluster is put together, which planes exist, and — most importantly — *why* each
non-obvious decision was made. Companion docs: [`roles.md`](roles.md) for per-role
reference, [`runbook.md`](runbook.md) for day-2 operations.

## Topology

```
                      ┌────────────────────────────────────────────┐
   Ansible control    │  site.yml (7 imports, ordered)             │
   node (your laptop/ │   1. preflight: control node + platform    │
   bastion)           │   2. base play: assert + base (common      │
        │ SSH         │      firewall) on managed_nodes            │
        │ become      │   3. desktop: GNOME on desktop group       │
        │ pipelining  │   4. k3s play on k3s_cluster: k3s_prereqs  │
        └────────────►│      → kernel_modules → longhorn_prereqs   │
                      │      → k3s server (k3s.orchestration 1.2.2)│
                      │      → k3s agents → Cilium → Argo CD       │
                      │   5. virtualization: cockpit on hypervisors│
                      │   6. nas: RustFS                            │
                      │   7. power: scheduled shutdown              │
                      └───────────────────┬────────────────────────┘
                                          │
                 ┌────────────────────────▼───────────────────────┐
                 │  k3s-01  (AlmaLinux 9/10 or Debian 13,         │
                 │          ansible_host = Tailscale IP           │
                 │          100.96.189.24)                       │
                 │                                                │
                 │  k3s server ──── Cilium 1.20.2 ──── Argo CD    │
                 │  (cluster-init,    (kube-proxy replacement,    │
                 │   secrets-enc,      Gateway API, Hubble,       │
                 │   no traefik)        L7 policies)              │
                 │                                                │
                 │  base common firewall + k3s_prereqs k3s rules  │
                 │  (public zone)   cockpit + libvirt            │
                 │  kernel: br_netfilter, overlay, iscsi_tcp,     │
                 │          dm_crypt + sysctls                    │
                 └────────────────────────────────────────────────┘
```

`inventory/hosts.yml` defines `k3s_cluster` with `server` and `agent` groups; the
single server today is `k3s-01`. `api_endpoint` is derived with Jinja from the first
server host, so adding a second server does not require editing the value by hand.
`managed_nodes` wraps `k3s_cluster` and drives the baseline plays.

## Network planes

Four planes coexist on one NIC. Keeping them conceptually separate is what makes the
firewall rules explicable:

| Plane | CIDR / identity | Carried by | Firewall treatment |
| --- | --- | --- | --- |
| Pod network | `10.42.0.0/16` | Cilium (cluster-pool IPAM) | trusted **source** on public zone |
| Service network | `10.43.0.0/16` | Cilium (kube-proxy replacement) | trusted **source** on public zone |
| Node LAN | e.g. `192.168.2.0/24` | Ethernet | k3s/Cockpit ports opened explicitly; advertised into the tailnet as a route |
| Tailnet | `100.64.0.0/10` | `tailscale0` interface | trusted **by interface**, not by CIDR |

Why interface-based trust for Tailscale: tailnet IPs are assigned dynamically and change
across re-auths; the `tailscale0` interface name is stable for as long as Tailscale runs.
Trusting the whole `/10` as a source would also outlive the interface it arrived on.
Pod interfaces (`lxc*`) are ephemeral per endpoint, so pods keep CIDR-based source trust —
the hybrid is deliberate: *trust identity where identity is stable, CIDR where it is not.*

`base` makes the LAN reachable **from the tailnet** with two mechanisms that belong to
different layers:

- `tailscale set --advertise-routes=192.168.2.0/24` — the node becomes a subnet router, so
  the tailnet can reach the LAN. Publishing a route is not the same as using it: it must be
  approved in the Tailscale admin console (or allowed by an `autoApprovers` tailnet policy
  rule), and this repo never touches the tailnet policy.
- `net.ipv4.ip_forward=1` — what actually moves packets between `tailscale0` and the LAN.
  `base` keeps it in `/etc/sysctl.d/99-tailscale.conf` so a hypervisor-only node is a
  working router without running the k3s play; `kernel_modules` writes the same key into
  the canonical `99-k3s.conf` for cluster nodes.

The other direction is *not* symmetrical: the LAN is not a second entrance to the tailnet.
`tailscale0` stays a trusted interface, so a tailnet identity reaching the LAN is still
authenticated by Tailscale, not by being on the switch.

Ports opened in the public zone, each owned by the role that needs it
(no central firewall role): `base` installs and starts `firewalld` on both
supported families, opens `41641/udp` (Tailscale), trusts `tailscale0` by
interface and enables masquerade; `k3s_prereqs` opens `6443/tcp` (apiserver),
`10250/tcp` (kubelet), `8472/udp` (VXLAN fallback), `4240/tcp` (Cilium health),
`80/tcp` + `443/tcp` (Gateway) and trusts the pod / service CIDRs as sources;
`cockpit` opens `9090/tcp` only after the web listener is probed active;
`desktop` opens the GSConnect phone-control range `1714-1764/tcp` +
`1714-1764/udp` (KDE Connect protocol: base 1716, transfers 1739-1764, legacy
1714-1715; UDP broadcast is discovery) on the TV node. Changes by the
roles that open ports are validated with `firewall-cmd --check-config`
before reload — except `desktop`, which applies its range directly via
`ansible.posix.firewalld` without that check.

Debian has no firewalld in its default install, so `base` installs it explicitly
(`firewalld` + `python3-firewall`, both direct packages under the no-recommends
policy). That keeps one firewall model across the two families instead of a
second nftables/ufw code path.

## k3s configuration

Pinned in `inventory/group_vars/all/00-defaults.yml`: **`k3s_version: v1.36.5+k3s1`**.

`server_config_yaml` turns k3s into "just the orchestration core":

| Setting | Value | Reason |
| --- | --- | --- |
| `flannel-backend` | `none` | Cilium owns pod networking; two overlays fight over packets |
| `disable-network-policy` | `true` | Cilium implements policy, not k3s's kube-router fork |
| `disable-kube-proxy` | `true` | Cilium `kubeProxyReplacement: true` |
| `disable` | `traefik` | Gateway API via Cilium replaces the bundled ingress |
| `cluster-init` | `true` | Embedded etcd bootstrap, no external datastore |
| `secrets-encryption` | `true` | Encrypt k8s Secrets at rest in the embedded store |
| `supervisor-metrics` | `true` | Scrapeable supervisor metrics |
| `write-kubeconfig-mode` | `"0600"` | kubeconfig readable by root only |

Cilium's `k8sServiceHost` points at the node's **LAN IP** (`192.168.2.201:6443`), not
`127.0.0.1` — the loopback shortcut broke L7/Envoy traffic when combined with Tailscale
(see the workaround below).

## Cilium + Tailscale: the one real fight

Two kernel-level features collided:

1. **Tailscale sets `net.ipv4.conf.*.src_valid_mark = 1`**, marking locally-originated
   packets for policy routing.
2. **Cilium's L7 proxy (Envoy)** returns traffic whose source is a local address, which
   the kernel drops/reorders under `accept_local` semantics.

Upstream issue [cilium/cilium#47591](https://github.com/cilium/cilium/issues/47591).
The fix shipped in this repo (`roles/cilium`):

- Drop-in `/etc/sysctl.d/90-accept_local.conf`:
  - `net.ipv4.conf.all.accept_local = 0` (host-facing, restores Tailscale's expectations)
  - `net.ipv4.conf.lxc*.accept_local = 1` (Cilium endpoint interfaces still accept
    local-sourced returns)
- `k8sServiceHost` moved from `127.0.0.1` to the node LAN IP so API traffic rides the
  normal datapath instead of loopback.

This is recorded as a **scoped workaround for an upstream bug**, not a design preference —
if the upstream fix lands and is backported to the pinned chart, the drop-in can go.

### Gateway API

Cilium does not ship Gateway API CRDs. `roles/cilium` applies the **standard channel
CRDs v1.6.1** with `kubectl apply --server-side --force-conflicts` *before* the Helm
release, so `gatewayAPI.enabled` never races a missing CRD, and re-runs converge despite
field-manager conflicts from previous installs.

## GitOps model

Argo CD is installed by Ansible (wave 0: cluster bootstrap) and then expects to be
managed from Git:

- **Wave policy** is encoded as labels/annotations (`healthy` / `sync-only`) and
  evaluated by custom **Lua health checks** for `Application`,
  `ClusterSecretStore`/`ExternalSecret`, and `Prometheus` resources — resources Argo CD
  does not know out of the box.
- **`server.insecure: true`**: TLS terminates at the Cilium Gateway (strip mode),
  matching Tailscale Serve at `https://my-cluster.lonk-mirfak.ts.net/argocd/` →
  `argocd-server:80`. No in-cluster cert rotation.
- **NetworkPolicies stay enabled** (Cilium strict mode) with two explicit allows:
  - `argocd-allow-ingress-portforward`: from kube-apiserver/host/remote-node to
    `8080/8083/8082` (Argo CD's port-forward pattern — deliberately *not* 80/443,
    which are Gateway-only).
  - `argocd-allow-ingress-tailscale`: from the `tailscale` namespace's
    `cluster-gateway` pod (plus namespace-only fallback) to `argocd-server:8080`.

Ansible's job stops at "Argo CD exists and can reach Git"; application syncs are the
GitOps layer's job.

## Storage

### Boot and root storage

The node boots from an unencrypted `/boot` and a LUKS2 root partition:

```
/dev/nvme0n1p3  LUKS2  UUID 9a4f6b4f-6163-4d09-91a6-72e9b444207d
  └─ systemd-cryptsetup (dracut initramfs)
       └─ /dev/mapper/nvme0n1p3_crypt
            └─ LVM  Aleph-vg
                 └─ root LV  →  /
```

`base` writes the scoped kernel parameters
`rd.luks.uuid=luks-9a4f6b4f-6163-4d09-91a6-72e9b444207d` and
`rd.lvm.vg=Aleph-vg`; it does not use unscoped `rd.luks=1`/`rd.auto`. dracut
builds the initramfs with `crypt`, `systemd`, `systemd-cryptsetup`, `tpm2-tss`
and `lvm`, so `systemd-cryptsetup` unlocks the root volume in early boot and LVM
can activate `Aleph-vg` before the root mount. When `tpm_unlock_enabled` is
true, the root crypttab line carries `tpm2-device=auto` and, once enrolled, a
TPM2 token unlocks it; the token is enrolled manually (the role only prepares the path) and the
passphrase keyslot remains as recovery.

`/boot` is not encrypted and is not measured by the TPM2 PCRs `0+7`; see the
runbook for the boot-integrity consequences. `/mnt/data` is a separate LUKS
volume opened with its own keyfile, not through this TPM2 path, and Longhorn
PVCs keep their own LUKS handling.

### Longhorn prerequisites

Longhorn itself is *not* installed by this playbook — only its **node prerequisites**
(`roles/longhorn_prereqs`), because the release belongs in GitOps:

- packages: `iscsi-initiator-utils`, `nfs-utils`, `cryptsetup`, `device-mapper`,
  `xfsprogs` on EL; `open-iscsi`, `nfs-common`, `cryptsetup`, `dmsetup`, `xfsprogs`
  on Debian
- kernel modules: `iscsi_tcp`, `dm_crypt` (persisted via `/etc/modules-load.d/longhorn.conf`)
- data path (`longhorn_prereqs_data_path`, role default `/var/lib/longhorn`; this
  cluster sets `/mnt/data` in `inventory/host_vars/k3s-01.yml`) must be **ext4 or xfs**,
  asserted with `findmnt` — Longhorn's `data_engine: v1` requires a real filesystem,
  not a bind mount over something exotic
- verification is two-stage: `modinfo` vs `modules.builtin` (missing for this kernel →
  **reboot required** report) then `lsmod` (available but not loaded → load it)
- packages are installed **before** the `modinfo` probe so a fresh node doesn't produce a
  false "reboot required"

## Host management surface

`roles/cockpit` **installs** Cockpit: the packages live in `vars/<os_family>.yml`
(`cockpit` + `cockpit-machines` on both families, plus `cockpit-storaged` +
`cockpit-packagekit` on Debian — only Recommends of the metapackage, so named
explicitly under the no-recommends policy; `cockpit-networkmanager` is omitted
because it needs NetworkManager) and are installed with
`ansible.builtin.package` — Debian has no Cockpit in any stock
cloud image, so asserting fails on a bare Debian host. What the role owns:

- enable and start `cockpit.socket`, then probe it with `systemctl` — `service_facts`
  does not see socket units — and assert one of `cockpit.socket` / `cockpit.service`
  is active. This gates the rest: if the console is not there, `9090` stays closed
- open `9090/tcp` in the host firewall on both families (`base` installs firewalld on
  Debian too); the explicit port is used instead of the firewalld `cockpit` service
  definition, which Debian does not guarantee
- libvirt stack when `cockpit_install_libvirt` is true (`libvirt`, `qemu-kvm`,
  `virt-install` on EL; on Debian the full list in `vars/Debian.yml`:
  `libvirt-daemon-system` — which already Depends on the QEMU/storage/network
  drivers — `libvirt-daemon-plugin-lockd`, `libvirt-clients`, `libvirt-dbus`,
  `virt-install`, `qemu-system-x86`, `qemu-utils`); socket units are probed per
  distro (`vars/Debian.yml` probes the monolithic `libvirtd*` sockets plus
  `virtlogd`/`virtlockd`, because trixie has no modular `virt*d` units) and
  the required sockets are asserted to listen (`virt*d` drivers on EL, the monolithic
  `/run/libvirt/libvirt-sock` on Debian)
- storage pool `default` at `/home/libvirt/images`, autostart, with the correct SELinux
  fcontext **`virt_image_t`** on the Red Hat family (verified: `qemu_image_t` is *wrong*);
  Debian confines its guests with AppArmor, which does not restrict custom pool paths
- **publishing the console in the tailnet** with `tailscale serve --bg --yes
  https+insecure://localhost:9090`, behind `cockpit_role_enabled` (see
  [`roles.md`](roles.md#cockpit) for why `https+insecure` and how the change signal is
  computed). This is not in `plays/virtualization.yml`: the play only lists roles, and the
  tunnel is a property of "this node has Cockpit", not of the play that happens to drive it.

## Decision log

Selected entries from the commit history (full history: `git log --oneline`):

| Commit | Decision |
| --- | --- |
| `a8adc64` | Helm releases driven from `values/`; token ceremony dropped — k3s handles tokens |
| `8660f13` | Helm + namespaces bootstrapped on first run (no chicken-and-egg) |
| `a63b5f8` | `helm-diff` pinned to `3.15.15` so idempotency checks can't drift upstream |
| `411b495` | libvirt storage pool managed from the Cockpit role (idempotent `virsh`) |
| `63fb0ca` + `b09adec` | Gateway API CRDs installed pre-chart with `--force-conflicts` |
| `6a4bd9f` | Tailscale trusted by interface; pod/service CIDRs as sources |
| `0f50c91` | L7 Envoy × Tailscale fix: `accept_local` drop-in + LAN `k8sServiceHost` |
| `8750b60` | Obsolete sysctl drop-ins removed; one canonical `99-k3s.conf` |
| encapsulated-roles | central firewall role deleted; `base` keeps only the common firewall, `k3s_prereqs` (new) and `cockpit` own their rules — per-role firewall, no central writer |

## What I'd do differently

Honest post-mortem notes, because a living doc should not pretend the path was straight:

- **Pin the upstream collection earlier.** Early runs pulled moving `k3s.orchestration`
  defaults; the tag pin (`1.2.2`) now protects us, but it arrived after two breakages.
- **`changed_when` discipline from commit one.** Several fix commits exist only because
  tasks reported `changed` on every run (Helm install without `changed_when`, deprecated
  `wait_timeout`). Every task now has an honest change signal — new tasks must too.
- **Probe sockets, not `service_facts`.** systemd *socket* units are invisible to
  `service_facts`; two separate fixes (Cockpit, libvirt) rediscovered this.
- **The dev overlays (`values-*.yaml`) are reference profiles**, not yet wired into the
  roles — selecting an overlay per inventory group is a natural next step.
