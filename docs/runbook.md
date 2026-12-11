# Runbook

Day-2 operations: verify, re-run, upgrade, and debug. Architecture rationale is in
[`architecture.md`](architecture.md); per-role inputs are in [`roles.md`](roles.md).

## First run

Install Tailscale and join the tailnet on the node first — `base` asserts the
daemon is already `Running` and refuses to continue without it.

```bash
ansible-galaxy collection install -r requirements.yml   # k3s.orchestration tag 1.2.2
$EDITOR inventory/hosts.yml                             # ansible_host + ansible_user per node
ansible-playbook site.yml --syntax-check
ansible-playbook site.yml
```

Supported first-run targets are AlmaLinux 9/10 and Debian 13 (trixie). On Debian,
use the netinst image, create the `ansible` user with sudo and `python3`, and give
`/mnt/data` (Longhorn) its own ext4/xfs filesystem. `/home` may live on the root
filesystem on Debian — the RustFS role only asserts xfs/ext4 (the old
dedicated-filesystem requirement was an AlmaLinux-era limitation, removed
2026-12-10). If an interim `/home` bind mount was used during migration, revert it
with the procedure under [Common failures](#common-failures) before rebooting.
Full AlmaLinux→Debian migration (backup planning → directory restore → Ansible):
[`migration-almalinux-debian.md`](migration-almalinux-debian.md). The
`base` role writes the no-recommends APT policy itself; do not pre-install it by
hand unless you are debugging that task.

What to expect, in order:

1. Base play (`base` on managed nodes, common firewall included) — mostly `ok`
   on a second run.
2. k3s play — `k3s_prereqs` + `kernel_modules` + Longhorn prereqs (all on
   `k3s_cluster`, before the server), then k3s server + agents — the upstream
   collection reports the cluster coming up.
3. Cilium — preflight fails early if helm/kubeconfig are missing.
4. Longhorn prereqs — may stop with **reboot required** if kernel modules are missing
   for the running kernel.
5. Argo CD — installs last, `wait` up to 900 s.
6. Virtualization play (`cockpit` on hypervisors, own `9090` rule).
7. Power play (`scheduled_shutdown` on the server) — arms the nightly
   `scheduled_shutdown_calendar` from `inventory/group_vars/server.yml`
   `America/Bogota` power-off; see [Nightly power-off](#nightly-power-off).

> **Reboot contract:** nothing reboots itself. If a role reports `reboot required`,
> reboot the node (or use `ansible.builtin.reboot`) and re-run the playbook — the
> second run must report `ok`, not `changed`. The one scheduled stop is the nightly
> power-off, documented under [Nightly power-off](#nightly-power-off).

## Re-runs and idempotency

```bash
ansible-playbook site.yml --check --diff    # dry run
ansible-playbook site.yml                   # must converge to ~all ok
ansible-lint                                # production profile (.ansible-lint)
```

An idempotency violation (a task flipping `changed` on every run) is a **bug**: check
`changed_when` on Helm tasks and the pinned `helm-diff` plugin
(`helm plugin list` → `helm-diff 3.15.15`).

## Verification checklist

```bash
# Cluster + dataplane
kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml get nodes
kubectl --kubeconfig /etc/rancher/k3s/k3s.yaml -n kube-system get pods
cilium status --wait                              # from a node with cilium CLI, or:
kubectl -n kube-system rollout status ds/cilium

# No kube-proxy, no flannel, no traefik
kubectl -n kube-system get ds | grep -E 'kube-proxy|flannel'   # expect: none
kubectl get pods -n kube-system -l app.kubernetes.io/name=traefik  # expect: none

# Gateway API
kubectl get gatewayclass,gateway

# GitOps
kubectl -n argocd get pods
kubectl get ciliumnetworkpolicy -n argocd

# Host firewall
firewall-cmd --list-all
firewall-cmd --check-config

# Kernel prerequisites
lsmod | grep -E 'br_netfilter|overlay|iscsi_tcp|dm_crypt'
sysctl net.bridge.bridge-nf-call-iptables net.ipv4.ip_forward
```

## Common failures

### `Refuse to open the port for a listener that does not exist` (cockpit)

The role **installs** `cockpit` + `cockpit-machines` itself on both families (plus
`cockpit-storaged`/`cockpit-packagekit` on Debian). If the
socket assertion still fails, Cockpit is installed but its console is not listening:
`systemctl status cockpit.socket` and `journalctl -u cockpit.socket -u
cockpit.service`. Check `9090` with `ss -ltn` or `curl -k https://localhost:9090`.
`base` installs firewalld on Debian too, and the role opens `9090/tcp` there, so
`firewall-cmd --list-ports` should show it on both families.

### Debian 13: verify the family-specific path

The Debian path shares every play and task with EL; only `vars/Debian.yml` changes.
After the first run:

```bash
# The policy the base role wrote (both must be false)
apt-config dump | grep -iE 'Install-Recommends|Install-Suggests'

# firewalld is installed and owns the same zones/ports as on EL
systemctl is-active firewalld
firewall-cmd --list-all

# GRUB regeneration went through update-grub
grep '^GRUB_CMDLINE_LINUX=' /etc/default/grub

# kdump-tools is the Debian service, not kdump.service; USE_KDUMP must be 1
# (the package ships 0, which disables kdump entirely)
grep '^USE_KDUMP=' /etc/default/kdump-tools
command -v makedumpfile
systemctl status kdump-tools.service
kdump-config show
```

Because recommends are disabled, a missing Cockpit module, QEMU driver, or Podman
network helper is a **package-list bug**, not an APT default: add the exact package to
the relevant `vars/Debian.yml` and re-run.

### `reboot required` from `kernel_modules` or `longhorn_prereqs`

The module is missing **for this kernel** (`modinfo` finds nothing and it is not in
`modules.builtin`). Reboot into the kernel that ships it (on EL, e.g. after
`kernel-modules-extra`; Debian ships the modules in `linux-image`) and re-run. If it
appears in `modules.builtin`, it is built-in — no reboot needed; the roles distinguish
these cases.

### Reverting an interim `/home` bind mount: `umount: target is busy`

During a migration an interim bind mount (`/srv/home` → `/home`) may exist only to
satisfy an old layout assumption. Reverting it looks trivial and is not:

- **Never delete files under `/home` while it is — or may still be — bind-mounted.**
  Paths resolve through the bind, so `rm -rf /home/alpha` deletes the *live* content
  in `/srv/home`, not the stale copy underneath. This exact mistake happened during
  the 2026-12-10 AlmaLinux→Debian migration (recovered from a pre-bind copy kept in
  `/root/home-tmp/`; the loss window was limited to files written while bound).
- Console and terminal shells hold the mount busy via their cwd. Find them first:

  ```bash
  sudo ls -l /proc/[0-9]*/cwd | grep /home
  ps -o pid,ppid,user,tty,lstart,cmd -p <pid>
  ```

- Safe sequence (verify each step before the next):

  ```bash
  sudo umount --lazy /home        # detach even with shells inside; they keep a
                                   # detached copy until they exit — do not work in them
  findmnt -T /home -o TARGET,SOURCE,FSTYPE   # must show the root filesystem
  mount | grep srv/home           # must be empty before copying anything
  sudo cp -a /srv/home/. /home/   # merge only; no deletions
  sudo kill <stale-shell-pid>     # only after ps confirms it is an idle leftover
  ssh <user>@<host> 'pwd; ls ~'   # fresh login lands in the real home
  ```

- Remove the bind line from `/etc/fstab` **before** any reboot, and keep the backup
  copy (`/root/home-tmp/`, `/srv/home/`) until the operator confirms deletion.

### Changing the network over SSH (Debian ifupdown): never cycle the only link remotely

LAN and Tailscale management traffic ride the same NIC. Running
`ifdown eno1`/`ifup bridge0` over SSH drops the link mid-change and leaves the host
unreachable until someone fixes it at the console — this happened on 2026-12-10
during the migration (hand-built `bridge0` over SSH; reverted from console).

Rules:

- Edit files and validate first: `ifquery eno1`, `ifup --no-act eno1`.
- Apply **hot only** over SSH (`ip addr add`, `ip route replace default`) — exactly
  what the `cilium` role does for `cilium_uplink_*`
  (`/etc/network/interfaces.d/<iface>`, installer DHCP stanza removed from the main
  file). Never `ifdown`/`ifup`/`ip link del` remotely.
- Full link cycling, when unavoidable, is a **console-only** operation with the
  rollback file (previous `/etc/network/interfaces*`) at hand.

### Cilium preflight: `helm` or kubeconfig missing

Run the k3s play first (`site.yml` covers it) — Cilium intentionally refuses to
bootstrap out of order.

### Cilium installs but L7/Envoy + Tailscale breaks DNS/API calls

The `accept_local` drop-in (`/etc/sysctl.d/90-accept_local.conf`) is missing or was
overwritten. Re-run the `cilium` role, verify:

```bash
sysctl net.ipv4.conf.all.accept_local          # expect: 0
sysctl net.ipv4.conf.lxc0.accept_local         # expect: 1 (per-endpoint)
```

Upstream tracker: [cilium/cilium#47591](https://github.com/cilium/cilium/issues/47591).

### Gateway API CRD apply conflicts

`--server-side --force-conflicts` is there on purpose (field-manager conflicts from
earlier installs). If `kubectl apply` still fails, check CRD versions:
`kubectl get crd gateways.gateway.networking.k8s.io -o jsonpath='{.spec.versions[*].name}'`
should include `v1`.

### Argo CD UI unreachable from the tailnet

Strict mode: everything is denied unless allowed. Check both policy layers:

```bash
kubectl get ciliumnetworkpolicy -n argocd      # both policies must exist
kubectl -n argocd describe netpol              # default-deny is expected; CNPs are the allows
kubectl -n tailscale get pods                  # cluster-gateway pod must be Running
```

Remember the port-forward pattern: port-forwards target `8080/8083/8082`, **not** 80/443
(those belong to the Gateway).

### Helm task reports `changed` every run

1. `helm plugin list` → confirm `helm-diff 3.15.15`.
2. Inspect the task's `changed_when` — it must key off the diff, not task success.

## Upgrades

Pinned versions move deliberately — bump one pin at a time, re-run, verify:

| Pin | Where |
| --- | --- |
| k3s | `inventory/group_vars/all/00-defaults.yml` → `k3s_version` |
| Cilium chart | `roles/cilium/defaults/main.yml` → `cilium_chart_version` |
| Gateway API CRDs | `roles/cilium/defaults/main.yml` → `cilium_gateway_api_version` |
| Argo CD chart | `roles/argocd/defaults/main.yml` → `argocd_chart_version` |
| helm-diff | `roles/k3s_prereqs/defaults/main.yml` |
| k3s-orchestration | `requirements.yml` → tag `1.2.2` |
| Helm values | `values/cilium/values.yaml`, `values/argocd/values.yaml` |

Suggested order: **k3s → Cilium (chart, then CRDs) → Argo CD**. After each step run the
verification checklist; the embedded-etcd `cluster-init` setup takes server upgrades one
node at a time.

## Adding a node

1. Add an `agent` host under `k3s_cluster` in `inventory/hosts.yml`.
   Add `inventory/host_vars/<host>.yml` for per-node hardware data when needed
   (for example `base_kernel_params`, `longhorn_prereqs_data_path`,
   `usb_autosuspend_vendors` — see `docs/inventory.md`).
2. Run `ansible-playbook site.yml` — the base play baselines it and the k3s
   play covers prereqs, agent join, and Longhorn prerequisites automatically.
3. Verify: `kubectl get nodes` shows the new node `Ready`.

## Nightly power-off

`roles/scheduled_shutdown` owns one systemd timer on the cluster server
(`plays/power.yml`, `hosts: server`). Power-on is out of band — BIOS RTC wake — so
nothing in the repo brings the node back.

```bash
# what is armed, and when it fires next
systemctl list-timers scheduled-shutdown.timer
systemd-analyze calendar "*-*-* 20:00:00 America/Bogota"

# cancel tonight without touching the repo
sudo systemctl stop scheduled-shutdown.timer

# re-arm with the configured calendar
ansible-playbook plays/power.yml

# inspect the units and the wall message
systemctl cat scheduled-shutdown.timer scheduled-shutdown.service
```

`Persistent=false` on purpose: a window missed while the node was off is not
replayed at boot. Setting `scheduled_shutdown_enabled: false` stops, disables and
**removes** both units — a flipped switch must not leave a live timer behind.

The stop is graceful (`shutdown -h now`), so k3s gets its stop timeout instead of
a hard reset; Longhorn volumes reattach and pods restart after the next boot.

## Systemd journal persistence

`base` keeps the systemd journal across reboots:

```bash
ansible-playbook plays/base.yml --ask-vault-pass   # /var/log/journal + Storage=persistent
```

(The inventory host is also in the `nas` group, so any play that loads
`group_vars/nas/` needs the Vault password too.)

Verify the live state, not only the files:

```bash
journalctl --list-boots | tail -5
```

## RustFS with Podman (NAS host)

RustFS is configured as a host service using Podman Quadlet (no Docker daemon or
Compose provider). Add these values to the encrypted
`inventory/group_vars/nas/vault.yml` file without displaying them:

```yaml
rustfs_ts_authkey: "<Tailscale auth key>"
rustfs_access_key: "<RustFS access key>"
rustfs_secret_key: "<RustFS secret key>"
```

Then set `rustfs_enabled: true` in `inventory/group_vars/nas/main.yml` and run:

```bash
ansible-playbook plays/nas.yml --ask-vault-pass
```

Quadlet shares the pod network between `rustfs-ts` and `rustfs`; only UDP
41642 is published on the host (41641 belongs to Aleph's host Tailscale daemon),
while the existing Serve configuration proxies to ports 9000 and 9001. RustFS
data lives on the 240 GB SSD at `/home/rustfs/data`; the old `/Data/Docker/rustfs`
copy is retained only until the new location is verified. Podman healthchecks with systemd restart unhealthy
containers, replacing the Compose `autoheal` sidecar.

Boot chain: `rustfs-pod` → `rustfs-ts` → `rustfs`. Each container unit orders
itself after the mount of its volumes; there is no storage-unlock dependency. Nothing runs `systemctl enable`: Quadlet regenerates
the transient units from `/etc/containers/systemd` and applies their
`[Install] WantedBy=` on every boot.

#### `rustfs.service` fails at boot with `result 'timeout'`

Quadlet starts the container with `podman run`. Mounting the data volume with
`:Z` made Podman relabel the whole dataset (>100k files on USB HDDs) on every
start, exceeding systemd's default `TimeoutStartSec=90 s`; `ExecStopPost` then
removed the container while `Restart=always` retried, so `podman ps` was empty
and the Tailscale sidecar logged `connection refused` on 127.0.0.1:9000.

The volume is mounted without `:Z`, the container runs with
`SecurityLabelDisable=true` (it is the only writer), and both units set
`TimeoutStartSec` to `rustfs_start_timeout` (300 s). Restart `rustfs-ts.service`
and `rustfs.service` after applying, or reboot to exercise the real boot path.
Delete stale `*.bak` files in `/etc/containers/systemd`.

## Nightly hygiene

- `git status` — clean tree; `main` is the deliverable.
- Re-run `site.yml` after any hand-edit on a node: **the playbook is the source of
  truth**, hand-edits are drift.
- `ansible-lint` + `ansible-playbook site.yml --syntax-check` before every commit.

### USB passthrough into a VM dropped (`device undefined bus undefined`)

Symptoms from the host (e.g. `Aleph`) and VM:

- the Realtek RTL9201R bridge (`0bda:9201`) is under `usbfs` and QEMU
  pins `/dev/bus/usb/<bus>/<addr>`; after a reset the kernel number changes;
- pass-through devices come back as `device undefined bus undefined`.

Apply:

1. Use managed hostdev in the VM XML (vendor/product instead of a raw
   `/dev/bus/usb/...` path), so libvirt redetects the bridge after reset.
2. Disable the aggressive autosuspend with `roles/usb_autosuspend`:
   ```bash
   ansible-playbook plays/virtualization.yml --tags usb_autosuspend
   ```
   or rerun `site.yml`; the role is part of the virtualization play.
   Verify the live setting, not just the file:
   ```bash
   for d in /sys/bus/usb/devices/*; do
     [ -r "$d/idVendor" ] || continue
     [ "$(cat "$d/idVendor"):$(cat "$d/idProduct")" = 0bda:9201 ] || continue
     echo "$d control=$(cat "$d/power/control")"
   done
   ```
   The role now fails the play if an attached bridge still reports
   `power/control=auto` after reloading and triggering udev.
3. Move the enclosures to a real USB 3 port (5000M+) and give them dedicated
   power — a shared low-current bus is the most common root cause.
4. If UAS still resets, force Bulk-Only Transport inside the VM and on the host:
   `options usb-storage quirks=0bda:9201:u`.

The existing `usbcore.quirks=0bda:9201:k` cmdline entry only disables Link
Power Management (`k`); it does not address UAS or autosuspend.

#### `usb usbN-portN: Cannot enable. Maybe the USB cable is bad?`

This loop is a **USB link-training/power failure**, not autosuspend and not a
naming problem. The bridge never enumerates, so no `/dev/disk/by-id` path
exists for the disk. Typical causes, in order:

1. Cable or connector (the kernel says it explicitly; swap the cable first).
2. Port or hub: try a different root port, avoid unpowered hubs, and check
   whether the device negotiated 5000M or fell back to 480M with `lsusb -t`.
3. Enclosure power: two 2.5" HDDs on bus power can brown out at spin-up; use a
   powered hub or an enclosure with its own supply.

If the retries persist after replacing the cable and moving to a rear USB 3
port, replace the enclosure/bridge or move the disk to SATA: the Realtek
RTL9201R is the common element in both disks' failures.
