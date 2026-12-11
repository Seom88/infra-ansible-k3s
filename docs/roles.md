# Roles

Per-role reference: what each role consumes, what it does, and which asserts fail loudly.
Play order is defined in [`../site.yml`](../site.yml) — six `import_playbook`
entries (`preflight`, `base`, `k3s`, `virtualization`, `nas`, `power`), one play per
function in [`../plays/`](../plays/). Shared tunables live in
[`../inventory/group_vars/`](../inventory/group_vars/) and per-node data in
[`../inventory/host_vars/`](../inventory/host_vars/); the layering rules are in
[`inventory.md`](inventory.md).

Order on the wire:

```
preflight → base → k3s (k3s_prereqs → kernel_modules → longhorn_prereqs
            → k3s server → k3s agents → cilium → argocd)
            → virtualization (cockpit → usb_autosuspend)
            → nas (rustfs)
            → power (scheduled_shutdown)
```

Firewall model: **no single firewall role.** `base` owns only the common
firewall (daemon running, Tailscale port/interface, masquerade); every other
rule lives in the role that needs it (`k3s_prereqs`, `cockpit`). A future
docker-only node would get `base` + its own role and zero k3s packages.

---

## `base`

**Purpose:** turn a clean Red Hat-family (EL9/EL10) or Debian 13 host into a
managed node — generic only, no k3s payload.

| | |
| --- | --- |
| **Runs on** | all managed nodes (`plays/base.yml`) |
| **Asserts** | `ansible_facts['os_family']` is a key in `base_supported_platforms` and its major version is listed there (`RedHat` → `9`, `10`; `Debian` → `13`); `plays/preflight.yml` runs the same check before any role |
| **OS data** | `vars/RedHat.yml` and `vars/Debian.yml` hold the per-family implementation: package names, kdump package/service/config, GRUB paths and the kdump status command; `defaults/main.yml` stays the public API |
| **Installs** | EL: `curl`, `tar`, `git`; Debian: `curl`, `ca-certificates`, `tar`, `git`, `firewalld`, `python3-firewall`, `chrony`, `iptables`, `kmod`, `python3-apt` |
| **APT policy** | on Debian, writes `/etc/apt/apt.conf.d/99norecommends` with `APT::Install-Recommends "false";` and `APT::Install-Suggests "false";` before the first package transaction, then refreshes the cache; `python3-apt` is bootstrapped explicitly when a minimal image omits it (and every optional package the stack needs is named in `vars/Debian.yml`) |
| **Journal** | keeps `/var/log/journal` and `Storage=persistent` via `base_journald_persistent` / `base_journald_storage`; handler restarts `systemd-journald` only when the drop-in or directory changes |
| **Verifies** | cgroup v2 marker `/sys/fs/cgroup/cgroup.controllers`; records SELinux status as a fact for later roles |
| **Common firewall** | ensures the firewall daemon (`firewalld` service) is running; opens `41641/udp` (Tailscale) in `base_firewall_zone` (`public`); trusts `tailscale0` by interface; masquerade on; validates with `firewall-cmd --check-config` before reload |
| **Kernel command line** | merges `base_kernel_params` (empty by default in the role; this cluster's values live in `inventory/host_vars/k3s-01.yml`) into `GRUB_CMDLINE_LINUX` and `/etc/kernel/cmdline` as authoritative values (existing tokens for a managed name are replaced in place, unmanaged tokens are preserved), regenerates GRUB with `grub2-mkconfig -o /boot/grub2/grub.cfg` on EL (with `--update-bls-cmdline` on BLS hosts) or `update-grub` on Debian, and checks each exact token reached `grub.cfg`; this host ships `crashkernel=512M,high` + `crashkernel=0,low` for the kdump reservation (Aleph has too little usable RAM below 4G for the automatic low reservation, which makes kernel 6.12 discard the high region too) and `usbcore.quirks=0bda:9201:k` |
| **kdump** | EL: installs `kdump-utils` (Alma 10) or `kexec-tools` (Alma 9), enables `kdump.service` and pins `auto_reset_crashkernel no` in `/etc/kdump.conf` so a kernel update cannot rewrite the `crashkernel=` value back to the failing range syntax. Debian: installs `kdump-tools` + `makedumpfile` (only a Recommend upstream, named explicitly under the no-recommends policy), flips `USE_KDUMP=1` in `/etc/default/kdump-tools` (the package ships it as `0`, which disables kdump entirely), enables `kdump-tools.service` and uses `kdump-config show` for the status probe; there is no `auto_reset_crashkernel` knob. Both families start the service only when the running kernel already reserved crash memory and assert `/sys/kernel/kexec_crash_loaded` is `1`; before the reboot they report the pending activation instead of failing |
| **Tailscale subnet router** | advertises `base_tailscale_advertise_routes` (empty by default; `192.168.2.0/24` is set in `inventory/group_vars/all/20-tailscale.yml`) with `tailscale set --advertise-routes`; reads the existing pref from `tailscale debug prefs` for an honest change signal; writes `net.ipv4.ip_forward=1` to `/etc/sysctl.d/99-tailscale.conf` (`kernel_modules` carries the same key in its own `99-k3s.conf`); asserts the daemon is `Running` first |
| **Switches** | `base_firewall_enabled` — other roles skip their own rules when it is false; `base_kdump_enabled` — installs and arms the crash capture kernel (requires a `crashkernel` entry in `base_kernel_params`) |

Advertising a route only *publishes* it: it carries traffic after it is
approved in the Tailscale admin console (or allowed by an `autoApprovers`
tailnet policy rule). The role never touches the tailnet policy file and says
so in its closing report.

Helm, `helm-diff`, `kernel-modules-extra` and `socat` used to live here and
were moved to `k3s_prereqs`: a docker-only or hypervisor-only node must not
pay for the k3s/Longhorn ecosystem.

## `k3s_prereqs`

**Purpose:** everything a k3s host needs before `k3s_server` runs — the k3s
payload that `base` no longer carries, plus the k3s firewall.

| | |
| --- | --- |
| **Runs on** | `k3s_cluster` (first in `plays/k3s.yml`, before `kernel_modules` + Longhorn prereqs + `k3s_server`) |
| **Installs** | `socat` on both families (`vars/RedHat.yml`, `vars/Debian.yml`; k3s/Longhorn-ecosystem troubleshooting only — grep shows no other consumer in this repo) |
| **Helm** | official `get-helm-3` script → `/usr/local/bin` |
| **helm-diff plugin** | pinned **3.15.15** — required for `kubernetes.core.helm` idempotency checks; `git` comes from `base` so the plugin clone cannot fail |
| **kernel-modules-extra** | version-pinned on EL10 (`k3s_prereqs_kernel_modules_extra_required_major` in `vars/RedHat.yml`), unversioned fallback elsewhere |
| **k3s firewall** | `6443/tcp`, `10250/tcp`, `8472/udp`, `4240/tcp`, `80/tcp`, `443/tcp` in `k3s_prereqs_firewall_zone` (defaults to `base_firewall_zone`); pod CIDR `10.42.0.0/16` + service CIDR `10.43.0.0/16` as trusted sources; `k3s_prereqs_extra_ports: []` extension point; validated with `firewall-cmd --check-config` |
| **Gating** | skips its firewall block when `base_firewall_enabled` is false (base runs first and guarantees the daemon) |

The EL package set and the `kernel-modules-extra` version rule live in
`roles/k3s_prereqs/vars/RedHat.yml`; `roles/k3s_prereqs/vars/Debian.yml` ships only
`socat` because Debian keeps the kernel modules in `linux-image` and has no
`kernel-modules-extra` package. `defaults/main.yml` stays the distro-neutral API.

**Why the pin matters:** unpinned `helm-diff` upgrades changed diff output semantics and
made `helm` tasks flap between `changed`/`ok`. The pin is the idempotency contract.

**Why no separate `k3s_firewall` role:** same hosts, same lifecycle, ~15 lines —
an extra role would only add indirection.

## `kernel_modules`

**Purpose:** kernel-level prerequisites with an honest reboot story.

| | |
| --- | --- |
| **Runs on** | `k3s_cluster` (`plays/k3s.yml`) |
| **Modules** | `br_netfilter`, `overlay` — persisted via template `k3s.conf.j2` → `/etc/modules-load.d/k3s.conf` |
| **Sysctls** | one canonical file `99-k3s.conf`: `bridge-nf-call-iptables/ip6tables=1`, `ip_forward=1`, inotify limits `8192 / 524288 / 16384` |
| **Detection** | `modinfo` vs `modules.builtin`: missing for this kernel → **reboot-required** report; built-in → OK; present → ensure loaded |
| **Cleanup** | obsolete drop-in `99-inotify.conf` removed (folded into `99-k3s.conf`) |

No forced reboots: the playbook reports and stops short of pretending the node is ready.

## `cockpit`

**Purpose:** host management surface — installed by the role, on both distros.

| | |
| --- | --- |
| **Runs on** | `hypervisors` (`plays/virtualization.yml`, after `base` in `site.yml`) |
| **Platforms** | EL9/EL10 (the rest of the repo) and Debian 13 (trixie); SELinux fcontext fixes are EL-only on Debian (AppArmor) |
| **Installs** | `cockpit` + `cockpit-machines` (the console and its Machines plugin) from `vars/<os_family>.yml`; on Debian also `cockpit-storaged` + `cockpit-packagekit`, which are only Recommends of the metapackage and would be skipped under the no-recommends policy (`cockpit-networkmanager` is deliberately omitted: it needs NetworkManager). It owns the socket too — `cockpit.socket` enabled and started |
| **OS data** | `vars/RedHat.yml` (EL packages, libvirt, SELinux policy tools, socket units incl. modular `virt*d`) and `vars/Debian.yml` (Debian libvirt set, monolithic layout: `libvirtd*` + `virtlogd`/`virtlockd` socket probes with only `libvirt` required, no SELinux tools) |
| **Probes** | `cockpit.socket` / `cockpit.service` via `systemctl` (`service_facts` cannot see socket units); asserts at least one is `active` after enabling the socket |
| **Firewall** | owns its rule on both families: opens `9090/tcp` in `cockpit_firewall_zone` (defaulting to `base_firewall_zone`) after the listener is probed active; skipped when `base_firewall_enabled` is false. Uses an explicit port instead of the firewalld `cockpit` service because Debian does not guarantee that service definition |
| **libvirt** | when `cockpit_install_libvirt: true`: installs the distro libvirt set from vars (`libvirt`, `qemu-kvm`, `virt-install` on EL; `libvirt-daemon-system`, `libvirt-daemon-plugin-lockd`, `libvirt-clients`, `libvirt-dbus`, `virt-install`, `qemu-system-x86`, `qemu-utils` on Debian); probes socket units and **asserts the required ones listen** (modular `virt*d` on EL, monolithic `libvirt` → `/run/libvirt/libvirt-sock` on Debian) |
| **Storage pool** | `default` pool at `/home/libvirt/images`, `autostart: true`; SELinux fcontext **`virt_image_t`** + `restorecon` on the EL path; on Debian, AppArmor does not confine custom pool paths by default |
| **Tailscale Serve** | after the firewall rule, publishes the console with `tailscale serve --bg --yes https+insecure://localhost:9090`; the whole block sits behind `cockpit_role_enabled`, so it can only run where Cockpit is managed |

`roles/cockpit/vars/RedHat.yml` and `vars/Debian.yml` are loaded through `include_vars` before the
first task; `defaults/main.yml` keeps the distro-neutral switches.

Why `https+insecure://`: Cockpit serves HTTPS on 9090 with a **self-signed**
certificate. `tailscale serve` terminates TLS with a tailnet-issued
certificate, and the `https+insecure` pseudo-protocol tailscale then skips
verification on the hop to the backend. A plain port would talk HTTP to a TLS
listener, and plain `https://` would fail the certificate check.

The mapping lives in tailscaled state, so it survives reboots and daemon
restarts without a unit file. Idempotency compares the target the node already
publishes (read from `tailscale serve status --json`, scheme + authority,
`localhost` folded into `127.0.0.1`) against the wanted one, and a closing
`assert` proves the mapping landed instead of trusting the exit code. Two
guards run first, both fail-loud: the daemon must report `Running`, and
`CertDomains` must be non-empty — otherwise `tailscale serve` opens an
interactive web-consent flow that would hang the playbook.

## `cilium`

**Purpose:** the cluster datapath — installed in a strict order.

1. **Preflight:** fail loudly if `helm` or `/etc/rancher/k3s/k3s.yaml` is missing
   ("run the k3s play first") — no half-installed Cilium.
2. **Gateway API CRDs v1.6.1** (standard channel): `kubectl apply --server-side
   --force-conflicts` *before* the chart — Cilium does not ship them, and server-side
   apply makes re-runs converge despite field-manager conflicts.
3. **Helm release:** chart **1.20.2**, namespace `kube-system`, `wait` 600 s,
   `history_max: 10`, values loaded from `values/cilium/values.yaml`.
4. **Tailscale × L7 workaround:** drop-in `90-accept_local.conf`
   (`all.accept_local=0`, `lxc*.accept_local=1`) for
   [cilium#47591](https://github.com/cilium/cilium/issues/47591).

Key values (justification in [`architecture.md`](architecture.md)):

| Value | Why |
| --- | --- |
| `ipam.mode: cluster-pool`, `10.42.0.0/16` | matches `cluster-cidr` |
| `k8sServiceHost: 192.168.2.201:6443` | LAN IP, not `127.0.0.1` — L7/Envoy fix |
| `kubeProxyReplacement: true` | k3s runs with `disable-kube-proxy: true` |
| `socketLB.hostNamespaceOnly: true` | correct service resolution from host-namespace pods |
| `gatewayAPI.enabled` + `enableAlpn`/`AppProtocol` | Gateway API datapath |
| `operator.replicas: 1` | single-node reality; HA comes from the GitOps profile |
| Hubble + relay + UI, Prometheus metrics/dashboards, Envoy | observability from day zero |

## `longhorn_prereqs`

**Purpose:** make nodes storage-capable; the Longhorn release itself is GitOps-owned.

| | |
| --- | --- |
| **Runs on** | `k3s_cluster` (`plays/k3s.yml`, before `k3s_server`) |
| **Asserts** | `data_engine == v1`; data path (`longhorn_prereqs_data_path`, role default `/var/lib/longhorn`; this cluster sets `/mnt/data` in `inventory/host_vars/k3s-01.yml`) is `ext4` or `xfs` via `findmnt` (enforce flag) |
| **Packages** | EL (`vars/RedHat.yml`): `iscsi-initiator-utils`, `nfs-utils`, `cryptsetup`, `device-mapper`, `xfsprogs`; Debian (`vars/Debian.yml`): `open-iscsi`, `nfs-common`, `cryptsetup`, `dmsetup`, `xfsprogs` |
| **Modules** | `iscsi_tcp`, `dm_crypt` — template `longhorn.conf.j2` → `/etc/modules-load.d/longhorn.conf` |
| **Ordering** | packages installed **before** `modinfo` probing — avoids a false "reboot required" on a fresh node |
| **Verification** | two-stage: `modinfo` vs `modules.builtin` (missing-for-kernel → reboot report) then `lsmod` (available but not loaded → assert distinct error and load); `iscsid` enabled; package versions reported |

The role no longer owns a site data path: `/var/lib/longhorn` is the neutral default,
and the dedicated SSD mount on this cluster comes from `host_vars`. Package details
live in `vars/RedHat.yml` and `vars/Debian.yml`; Debian uses the `apt` package-facts
manager and `open-iscsi`'s `iscsid` unit.

## `argocd`

**Purpose:** GitOps control plane, network-locked from the start.

| | |
| --- | --- |
| **Runs on** | first server |
| **Preflight** | same fail-loud helm/kubeconfig check as `cilium` |
| **Helm release** | chart **10.9.2** (`argoproj.github.io/argo-helm`), namespace `argocd`, `wait` 900 s, values from `values/argocd/values.yaml` |
| **Prod shape (HA)** | controller ×2; server + repoServer HPA `minReplicas: 2`; applicationSet ×2 |
| **Dev overlay** | `values/argocd/values-dev.yaml`: 1+1+1 with resource limits for an 8 GiB node |
| **Health** | custom **Lua** checks: `Application` wave-policy labels (`healthy`/`sync-only`), `ClusterSecretStore`/`ExternalSecret`, `Prometheus` |
| **Ingress** | `server.insecure: true` — TLS at the Cilium Gateway, strip mode, path `/argocd` |
| **NetworkPolicy** | **kept enabled** (Cilium strict mode ⇒ explicit allows, `defaultDenyIngress: false`) |
| **CiliumNetworkPolicies** | `argocd-allow-ingress-portforward` (kube-apiserver/host/remote-node → 8080/8083/8082; the port-forward pattern — never 80/443 on pod ports) and `argocd-allow-ingress-tailscale` (tailnet gateway pod → `argocd-server:8080`) |

---

## Conventions every role follows

- **Defaults-driven:** tunables in `defaults/main.yml` + inventory (`group_vars/` for
  site/cluster policy, `host_vars/` for per-node data), never hard-coded in tasks.
- **OS layout:** `defaults/` is the public API; `roles/<role>/vars/<os_family>.yml` is
  internal implementation loaded with `include_vars` (it wins over inventory). Both
  `RedHat.yml` (EL9/10) and `Debian.yml` (Debian 13) ship for every role with
  OS-specific logic: `base`, `k3s_prereqs`, `longhorn_prereqs`, `cockpit`, `rustfs`.
- **No implicit Debian dependencies:** `base` disables APT recommends/suggests
  (`/etc/apt/apt.conf.d/99norecommends`). If a role needs a component that Debian
  only ships as a `Recommends` (Cockpit modules, QEMU/storage drivers, Podman's
  network stack), name it explicitly in `vars/Debian.yml`.
- **Firewall ownership:** `base` owns the common firewall only; each role owns
  its own rules and gates them on `base_firewall_enabled`. Never centralize
  per-service ports in one role again.
- **Stable paths:** resolve repo files relative to `inventory_dir`
  (as `cilium`/`argocd` do for `values/`), never `playbook_dir` — the latter
  breaks when plays move under `plays/`. `group_vars` lives next to the
  inventory (`inventory/group_vars/`), not at the repo root.
- **Module before command:** check for an Ansible module before reaching for
  `command`/`shell` (`stat`/`slurp`/`package`/`systemd`/`template`/`lineinfile`
  over shell one-liners — e.g. probing a binary's existence by path with `stat`,
  never with the shell builtin `command -v`, which does not exist outside a
  shell). `command` stays for operations with no module equivalent (CLI-only
  tools: `tailscale`, `virsh`, `semanage`, `helm`, `modinfo`, `findmnt`,
  `systemd-analyze`, `update-grub`/`grub2-mkconfig`) and is marked
  `# noqa: command-instead-of-module` there.
- **Fail-loud:** missing prerequisites `assert` with an actionable message
  (what's missing, what to run, whether a reboot is needed) instead of continuing.
- **Honest `changed_when`:** re-runs report `ok`, not `changed` — enforced with the
  pinned `helm-diff`, `systemctl is-active` probes, and `creates`/`removes` guards.
- **No secrets in git:** no tokens, no kubeconfigs — k3s generates credentials and the
  role only reads the root kubeconfig in place (`0600`).

## `rustfs`

**Purpose:** run RustFS on the host's 240 GB SSD, reached through a Tailscale
sidecar, without adding a Docker daemon or depending on any block device.

| | |
| --- | --- |
| **Runs on** | `nas` (`plays/nas.yml`), gated by `rustfs_enabled` (false until credentials are in Vault) |
| **Runtime** | rootful Podman Quadlet; Tailscale and RustFS share a pod network namespace |
| **Data** | `/home/rustfs/{data,config,ts-state}`; verifies the path is on a dedicated `xfs`/`ext4` filesystem and not on `/` before start |
| **Secrets** | `rustfs_ts_authkey`, `rustfs_access_key`, and `rustfs_secret_key` from the ignored Ansible Vault file; deployed only as root-owned `0600` env files with task output/diff suppressed |
| **Tailscale** | `/dev/net/tun`, `NET_ADMIN`, `NET_RAW`, kernel networking, UDP 41642 by default (distinct from the host's Tailscale UDP 41641); existing `config/serve.json` is preserved and mounted read-only |
| **Health/recovery** | Podman healthchecks; unhealthy containers are killed and systemd restarts their Quadlet services, replacing the Docker autoheal container |
| **SELinux** | Tailscale state/config keep private `:Z` labels; the RustFS data mount disables label separation (`SecurityLabelDisable`) so Podman does not relabel the whole data tree on every start |
| **Start timeout** | `TimeoutStartSec={{ rustfs_start_timeout }}` (300 s), above systemd's 90 s default for cold starts |

The role does not install Docker or `podman-compose`; Quadlet lets systemd
manage the containers directly. It remains disabled until credentials are
added to `inventory/group_vars/nas/vault.yml`. OS-specific runtime/package
assumptions live in `roles/rustfs/vars/RedHat.yml` (Podman) and
`roles/rustfs/vars/Debian.yml` (Podman plus the explicit rootful network stack:
`netavark`, `aardvark-dns`, `nftables`, `crun`, `conmon`, `containers-common`);
`defaults/main.yml`
stays the public API. Its `41642/udp` firewalld rule is gated on
`base_firewall_enabled` only, because `base` installs firewalld on both families.

## `usb_autosuspend`

**Purpose:** make Realtek RTL9201R USB mass-storage bridges stable on host
hypervisors that USB-pass them through to TrueNAS.

| | |
| --- | --- |
| **Runs on** | hypervisors (`virtualization` play, tagged `usb_autosuspend` for targeted runs) |
| **Switch** | `usb_autosuspend_enabled` (default **true**) |
| **Devices** | `usb_autosuspend_vendors` is empty in the role defaults; this host sets `["0bda:9201"]` in `inventory/host_vars/k3s-01.yml` |
| **What it installs** | `/etc/udev/rules.d/51-usb-autosuspend.rules` (`power/control=on`, `power/autosuspend_delay_ms=-1`) and `/etc/modprobe.d/50-usb-rtl9201.conf` (`usb-storage quirks=...:u`) |
| **Intent** | keep the bridges powered at idle and avoid UAS-related resets that break the QEMU `usb-host` path mapping (`device undefined bus undefined`) |
| **Apply at runtime** | reload + `udevadm trigger --action=change --subsystem-match=usb`; the role then reads every attached bridge's sysfs `power/control` and fails if it is still `auto`. The modprobe drop-in takes effect on the next `usb-storage` module load (reboot; never reload it under mounted disks) |
| **Not a fix for** | `Cannot enable. Maybe the USB cable is bad?` — that is a physical link/power failure (cable, port, unpowered hub, enclosure supply), not autosuspend |

The role does not remove the host's `usbcore.quirks` entry for `0bda:9201:k`
(from `base_kernel_params` in `host_vars/k3s-01.yml`), which only disables Link Power
Management. Keep it; the two settings are complementary.

## `scheduled_shutdown`

**Purpose:** stop paying for an idle hypervisor overnight — the power-off half
of the daily cycle.

| | |
| --- | --- |
| **Runs on** | `server` (`plays/power.yml`), deliberately not `managed_nodes`, so a standby or docker-only node never inherits the schedule |
| **Switch** | `scheduled_shutdown_enabled` (default **true**); `false` stops, disables **and removes** both units |
| **Installs** | `/etc/systemd/system/scheduled-shutdown.service` + `.timer` (`0644`) |
| **Calendar** | `scheduled_shutdown_calendar` — set in `inventory/group_vars/server.yml` (`*-*-* 20:00:00 America/Bogota`); the role default is empty, and the zone suffix is explicit so the host clock zone is irrelevant |
| **Validates** | `systemd-analyze calendar` runs **before** any unit is written: a malformed expression or an unknown zone fails the play instead of arming a wrong timer |
| **Power-off** | `Type=oneshot` → `/usr/sbin/shutdown -h now "<wall message>"`; graceful, so k3s and libvirt get their stop timeout |
| **`Persistent=false`** | a missed window is never replayed — `Persistent=true` would power the node off right after a cold start |

Power-on is out of band (BIOS RTC wake) and the role never touches it. Nothing
drains the node first: a single-node cluster has nowhere to drain to, so
workloads stop with the node and recover on the next boot. A changed calendar
restarts the timer through a handler, so the new expression is armed right away
instead of waiting for the next reload.
