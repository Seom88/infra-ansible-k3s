# Runbook

Day-2 operations: verify, re-run, upgrade, and debug. Architecture rationale is in
[`architecture.md`](architecture.md); per-role inputs are in [`roles.md`](roles.md).

## First run

Install Tailscale and join the tailnet on the node first — `base` asserts the
daemon is already `Running` and refuses to continue without it.

```bash
ansible-galaxy collection install -r requirements.yml   # k3s.orchestration tag 1.3.0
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
hand unless you are debugging that task. On Debian, `base` also writes the
deb822 `/etc/apt/sources.list.d/debian.sources` (`main contrib non-free
non-free-firmware` for trixie/trixie-updates/trixie-security). It deliberately
does **not** delete the installer's classic `/etc/apt/sources.list`: on
k3s-01 that file still carries `main non-free-firmware` for the same suites,
so after the first applying run `apt update` warns that targets are
"configured multiple times". Verify `debian.sources` is in place and
`apt-get update` succeeds, then remove the duplicated `deb`/`deb-src` lines
from `/etc/apt/sources.list` by hand (keep any third-party lines, e.g.
Tailscale's own file in `sources.list.d/`). The managed `debian.sources` is
the only Debian source that matters afterwards.

What to expect, in order:

1. Base play (`base` on managed nodes, common firewall included) — mostly `ok`
   on a second run.
2. Desktop play (`desktop` on the `desktop` group, right after base) —
   GNOME/GDM3 autologin for `seom`, system dconf TV settings, the
   `1714-1764` GSConnect firewall range and the Flathub/Bazaar bootstrap.
   The rest of the phone bootstrap is manual, once: configure RDP over SSH
   (`grdctl`), connect RDP from a laptop, install GSConnect from
   extensions.gnome.org in Extension Manager and accept the phone pairing.
   **Never** install the Debian `gnome-shell-extension-gsconnect` package
   alongside the web install — both share the same UUID and conflict.
   Expect the first input event after a GSConnect reconnect to be lost
   (press twice; upstream GSConnect issue #1836). If the desktop play dies
   in the firewalld task with `org.freedesktop.DBus.Error.NoReply` and
   every `firewall-cmd` times out, firewalld itself is hung (on k3s-01:
   NetworkManager's first start enumerated 81 LXD `lxc*` veths and flooded
   it with per-interface zone changes): `systemctl restart firewalld`,
   verify with `firewall-cmd --state`, then re-run the play — the role now
   deploys the NM `unmanaged-devices` drop-in before installing packages
   and restarts NM, so the flood cannot recur.
   After the desktop play, verify the Mission Center host deps (the app
   itself stays a manual Flatpak install): `command -v nethogs; getcap
   $(readlink -f $(command -v nethogs)); sensors` — the M920q may expose no
   fan (`/sys/class/hwmon/*/fan*_input` empty) even after detection.
3. k3s play — `k3s_prereqs` + `kernel_modules` + Longhorn prereqs (all on
   `k3s_cluster`, before the server), then k3s server + agents — the upstream
   collection reports the cluster coming up.
4. Cilium — preflight fails early if helm/kubeconfig are missing.
5. Longhorn prereqs — may stop with **reboot required** if kernel modules are missing
   for the running kernel.
6. Argo CD — installs last, `wait` up to 900 s.
7. Virtualization play (`cockpit` on hypervisors, own `9090` rule).
8. Power play (`scheduled_shutdown` on the server) — arms the nightly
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
(`helm plugin list` → `helm-diff 3.15.16`).

### Scheduled idempotency check

`.github/workflows/idempotency.yml` runs weekly on Monday at 09:00
`America/Bogota` and can also be started by hand with `workflow_dispatch`. The
cron is `0 14 * * 1` in UTC: Bogotá is UTC-5 all year (no DST), so 14:00 UTC is
09:00 local — well inside the daytime window before the 22:00 nightly power-off.

The job shares the `deploy-main` concurrency group with the deploy job, so it
waits for (or runs before) an apply instead of overlapping it. It uses the same
self-hosted runner, `production` environment and `RUSTFS_*` secrets as `deploy`.
It converges the node with a first `site.yml` run, then evaluates the second
run. `scripts/check_idempotency.py` sums `changed`, `failed` and `unreachable`
across every host line of every `PLAY RECAP` block and writes the second-run log
as the `idempotency-second-run` artifact.

**Warn-only by default.** A second run with `changed > 0` produces a
`::warning` annotation with the counter summary and the log path, but the
workflow stays green. A second run that fails on its own or produces no recap
still fails the job: a missing/empty second-run log is treated as an
incomplete run (exit 2, same as no `PLAY RECAP`), never skipped silently.

To harden the check, create a repository variable
(`Settings > Secrets and variables > Actions > Variables`) named
`IDEMPOTENCY_STRICT` with the value `true`. The workflow passes
`${{ vars.IDEMPOTENCY_STRICT || 'false' }}` to the parser; in strict mode
`changed > 0` **or** `failed`/`unreachable > 0` becomes a `::error` and a
non-zero exit (even when `changed = 0`). Remove or set the
variable to `false` to return to warn-only.

**Limitation:** because the job uses `environment: production`, the same human
gate applies. If that environment has required reviewers, a scheduled run waits
for approval (or is blocked) just like a manual deploy; the schedule alone does
not bypass the gate. Scheduled workflows also only run from the default branch.
Keep the `RUSTFS_*` secrets scoped to the environment, not the repository.

## Molecule role tests

`scheduled_shutdown` has a [Molecule](https://molecule.readthedocs.io/) scenario
(`roles/scheduled_shutdown/molecule/default/`) that applies the role inside a
disposable **systemd container** (Debian 13 image
`docker.io/geerlingguy/docker-debian13-ansible`, pinned by digest in
`molecule.yml`, privileged,
`--cgroupns=host`, `/sys/fs/cgroup` bind-mounted) and runs the full sequence:
create → converge → idempotence → verify → destroy. CI runs it as the `molecule`
job in `.github/workflows/ci.yml`. No `prepare.yml` is needed: the image ships
python3/sudo/systemd and the role installs no packages.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-ci.txt
ansible-galaxy collection install -r requirements.yml
# Molecule 26 checks for the podman driver's collection before its galaxy
# dependency step runs, so install it into the default collections path first:
ansible-galaxy collection install --force \
  -r roles/scheduled_shutdown/molecule/default/collections.yml \
  --collections-path "$HOME/.ansible/collections"
cd roles/scheduled_shutdown
molecule test            # full sequence; container is destroyed afterwards
```

`verify.yml` is read-only: it asserts both unit files exist with the test
calendar/message from `converge.yml` (`*-*-* 23:30:00 America/Bogota`),
that `scheduled-shutdown.timer` is enabled and active, and that
`systemd-analyze calendar` accepts the expression. Two naming details:
Molecule's prerun installs the role under its galaxy FQCN
(`infra_k3s.scheduled_shutdown`), which is what `converge.yml` includes.
`collections.yml` in the scenario directory declares `containers.podman`
for the driver playbooks, but Molecule's galaxy dependency step does not
read it from there by default: install it explicitly first (CI step /
command above) before `molecule test`.

**Candidates vs. exclusions.** A role belongs in the matrix only if everything
it touches can exist inside a container: files, templates and systemd units,
with no kernel modules, firewalld, GRUB, TPM, k3s, rootful Podman or real
hardware paths. Today that is `scheduled_shutdown` alone. Excluded on purpose:
`base`, `k3s_prereqs`, `kernel_modules`, `longhorn_prereqs`, `cockpit`, `desktop`
and `tpm_unlock` (kernel/firewall/GRUB/TPM/desktop), `cilium` and `argocd`
(cluster/Helm), `rustfs` and `github_runner` (rootful Podman services).
`usb_autosuspend` also stays out: it writes live sysfs/udev state.

**Adding a role:** create `roles/<role>/molecule/default/` with `molecule.yml`
same shape as the example (podman driver, systemd image, privileged,
cgroupns/volumes), a `collections.yml` if the driver needs it, `converge.yml`
applying the role under its galaxy FQCN with explicit test variables, and a
read-only `verify.yml`; prove `molecule test` passes locally; then add the
role name to the `molecule` job matrix in `.github/workflows/ci.yml`
(`fail-fast: false` keeps one role's failure from hiding another's).

## Verification checklist

`ansible-playbook plays/verify.yml` automates the node and workload core of this
checklist (node Ready, Cilium/Argo CD rollouts, no kube-proxy/flannel, firewall,
shutdown timer, optional RustFS/GitHub runner services, kernel modules and sysctls).
The CI deploy job runs it after `site.yml`; a failed check turns the deploy red. The
commands below remain useful for inspecting a specific subsystem.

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

1. `helm plugin list` → confirm `helm-diff 3.15.16`.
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
| k3s-orchestration | `requirements.yml` → commit SHA (tag in the comment) |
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

## TPM2 unlock of the root LUKS volume

`roles/tpm_unlock` prepares the boot path — dracut, the root crypttab line and
the initramfs — but it never enrolls the token. Enrollment is a manual operator
step because it consumes a LUKS2 keyslot and must happen on the unlocked host.
The role runs as part of `plays/base.yml` after `base`; the first run prepares
the path and prints the enrollment command.

### Preconditions

- root is LUKS2 (`cryptsetup luksDump /dev/nvme0n1p3` → `Version: 2`), the TPM2
  resource manager exists (`/dev/tpmrm0`), and Secure Boot is enabled;
- the existing LUKS passphrase is known and stored outside the repo — it is the
  recovery path;
- physical or serial-console access for any boot that may prompt for a
  passphrase (boot tests, rollback, firmware-change recovery). The initrd
  carries no SSH login, and Tailscale/LAN management paths only exist after
  root has mounted, so neither can answer a passphrase prompt.

### First run: prepare the boot path

```bash
ansible-playbook plays/base.yml --limit k3s-01 --ask-vault-pass
# or the full site play:
ansible-playbook site.yml --limit k3s-01 --ask-vault-pass
```

The role installs dracut/TPM2 userspace, writes
`/etc/dracut.conf.d/99-tpm2-unlock.conf`, rewrites only the
`nvme0n1p3_crypt` line in `/etc/crypttab`, rebuilds the running kernel's
initramfs and prints the enrollment command. It does **not** enroll anything.
Read the output: the `lsinitrd` assertion must pass and the role must not report
a missing `rd.luks.uuid=`/`rd.lvm.vg=` token. Until the token is enrolled, the
next boot still asks for the passphrase.

### Enroll the TPM2 token (manual)

While the root volume is unlocked, as root:

```bash
sudo systemd-cryptenroll --tpm2-device=auto --tpm2-pcrs=0+7 /dev/nvme0n1p3
```

It asks for the current LUKS passphrase to unlock the volume, then writes a new
`systemd-tpm2` token bound to PCRs `0+7`; the passphrase keyslot stays. Verify:

```bash
sudo cryptsetup luksDump /dev/nvme0n1p3 | grep -A6 -i tokens   # systemd-tpm2
sudo systemd-cryptenroll --tpm2-device=list                    # the TPM is visible
```

### Record the enrollment and re-run

After the token exists, re-run the play. No inventory variable needs
flipping: the role detects the `systemd-tpm2` token and records
`/etc/tpm-unlock/token-enrolled` on the host. From then on, a run that finds
the marker but no token fails instead of only printing the command, so a
lost or wiped enrollment cannot pass unnoticed. (`tpm_unlock_require_token:
true` remains available as an override to fail even before any enrollment.)

```bash
ansible-playbook plays/base.yml --limit k3s-01 --ask-vault-pass
```

### Reboot and verify

```bash
sudo reboot
# no passphrase prompt should appear
cryptsetup status nvme0n1p3_crypt
journalctl -b | grep -i cryptsetup
```

`cryptsetup status` should show the LUKS2 device and mapper; the journal should
show `systemd-cryptsetup` unlocking it through the token before the root mount.
Run this reboot — and any other boot that may prompt — from the physical or
serial console, for the reason given in Preconditions.

### Fallback boot and permanent rollback

If the token no longer unseals — the actual emergency, for example after a
firmware or Secure Boot change — no GRUB edit is needed: the TPM2 attempts
fail, `systemd-cryptsetup` falls back, and with `headless=0` on the root
crypttab line it prompts for the passphrase. Boot from the console and enter
it.

Trying to *force* a passphrase prompt while a valid token is enrolled is
different, and there is no *supported* GRUB-only way to do it on systemd 257:
no `rd.luks.options=` form disables every TPM attempt.
Pressing `e` in GRUB and appending a UUID-scoped override that omits
`tpm2-device=` —

```
rd.luks.options=9a4f6b4f-6163-4d09-91a6-72e9b444207d=luks,discard,x-initrd.attach,headless=0
```

— disables the strict systemd TPM2 attempt (which only runs when
`tpm2-device=` is present), but it does not guarantee a prompt: when the
crypttab key file is `none`, `systemd-cryptsetup` also tries the generic
libcryptsetup token plugins, which auto-discover the TPM, and the plugin is
present in this initrd because of the `tpm2-tss` dracut module. If the token
still unseals, that boot may succeed unattended despite the override; an
unattended result does **not** prove the passphrase prompt works. Do not use
`tpm2-device=no` either: it is not a documented value — anything other than
`auto` is parsed as a device path, so it only "works" via an invalid-device
error. (The code has a `SYSTEMD_CRYPTSETUP_USE_TOKEN_MODULE=0` kill switch
for the plugin path. Kernel-command-line `systemd.setenv=` is documented in
general and can inject it into the initrd systemd, but the variable itself is
listed as unsupported with no stability guarantee (`docs/ENVIRONMENT.md`) and
is not documented for this purpose, and the combination is untested on this
host. Do not rely on it — use the wipe-slot test below.)

The scoped form still matters for the override above: a bare
`rd.luks.options=...` only sets defaults for devices specified solely on the
kernel command line without a crypttab entry, so it does not override the
root line. The UUID-scoped form replaces the entry's option list for that
boot, so repeat the options the root entry needs (`x-initrd.attach` in
particular).

To positively test the passphrase prompt while the token is valid, remove
the token temporarily (this wipes TPM2 slots only, never the passphrase
slot), reboot from the console, confirm the prompt, then re-enroll:

```bash
sudo systemd-cryptenroll --wipe-slot=tpm2 /dev/nvme0n1p3
sudo reboot   # from the physical/serial console; expect a passphrase prompt
# afterwards, re-enroll with the command under "Re-enrollment" below
```

To disable TPM2 unlock permanently, restore the manual state, wipe the TPM2
slot, and prove the rebuilt initrd boots with a passphrase:

```bash
# 1. edit /etc/crypttab: remove tpm2-device=auto,headless=0 from the
#    nvme0n1p3_crypt line, keep luks,discard,x-initrd.attach
# 2. remove the dracut drop-in and the enrollment marker
sudo rm /etc/dracut.conf.d/99-tpm2-unlock.conf
sudo rm -f /etc/tpm-unlock/token-enrolled
# 3. wipe the TPM2 keyslot (mandatory: TPM2 slots only, never the
#    passphrase slot; without this the token may still be attempted by the
#    generic libcryptsetup plugin path described above)
sudo systemd-cryptenroll --wipe-slot=tpm2 /dev/nvme0n1p3
# 4. rebuild the running kernel image (same form as the role's handler)
sudo dracut --force /boot/initrd.img-$(uname -r) $(uname -r)
# 5. the rebuilt image must still carry the root unlock path, LVM included
sudo lsinitrd /boot/initrd.img-$(uname -r) | grep -E 'etc/crypttab|systemd-cryptsetup|dm-crypt|usr/sbin/lvm|etc/lvm/lvm.conf'
#    and its crypttab copy must keep the root line (luks,discard,
#    x-initrd.attach) with no tpm2-device= left on it
sudo lsinitrd -f /boot/initrd.img-$(uname -r) /etc/crypttab | grep 'nvme0n1p3_crypt'
```

Then set `tpm_unlock_enabled: false` in `inventory/host_vars/k3s-01.yml` so the
role does not re-add the drop-in on the next run. The role has no automatic
undo: disabling it stops managing the files but leaves them in place. Finish
with a console reboot: expect a passphrase prompt, then confirm after login
that `cryptsetup status nvme0n1p3_crypt` is active,
`journalctl -b | grep -i cryptsetup` shows no TPM2 token unlock, and
`cryptsetup luksDump /dev/nvme0n1p3` shows no `systemd-tpm2` token while the
passphrase keyslot remains.

### Re-enrollment after a firmware or Secure Boot change

PCR 0 (firmware code) and PCR 7 (Secure Boot state/certificates) change on BIOS,
UEFI, Secure Boot or firmware updates, so the old token no longer unseals. With
the passphrase still valid, replace the token:

```bash
sudo systemd-cryptenroll --wipe-slot=tpm2 --tpm2-device=auto --tpm2-pcrs=0+7 /dev/nvme0n1p3
```

The enrollment is completed first; the old TPM2 slots are wiped only if it
succeeds.

### What the PCR choice does and does not protect

PCRs `0+7` bind the token to firmware code and Secure Boot state; kernel
upgrades do not change either, so they do not require re-enrollment. They do
**not** protect an unencrypted `/boot`: a modified kernel or initramfs is not
measured by PCR 0 or 7, so the TPM would still unseal the root key. Treat boot
integrity as part of the threat model: set a UEFI administrator password,
disable removable boot devices, and keep `/boot` on the internal disk. For
stronger binding, use a Unified Kernel Image (UKI) with `systemd-boot` and
`ukify`, enroll PCR 11 (optionally signed), or use `systemd-pcrlock`; those
measure the kernel/initramfs path that `0+7` does not.

### Troubleshooting

| Symptom | Cause and action |
| --- | --- |
| `TPM2 support not installed` | systemd cannot load its TPM2 stack. Install `tpm2-tools` (it pulls `libtss2`) and check `systemd-cryptenroll --tpm2-device=list`. If it persists in the initrd, re-run `plays/base.yml` so dracut rebuilds the image with `libtss2-esys` and the TPM2 token plugin (the role asserts both); only if it still persists after the rebuild does the systemd build lack TPM2 support. |
| `TPM does not support AES-128-CFB` | the TPM/firmware lacks the symmetric mode systemd uses to seal the key. `tpm2-tools`/`libtss2` are necessary but cannot add it; check `tpm2_getcap algorithms`. Without it, stay on the passphrase keyslot. |
| Token present but boot asks for a passphrase | expected fallback when the token does not unseal. Confirm `headless=0` is on the root crypttab line and `tpm2-device=auto` is present; the passphrase still boots. |
| `rd.luks.uuid=` or `rd.lvm.vg=` missing | the initramfs cannot find root or activate the VG. Check `/proc/cmdline` and `/etc/default/grub`, fix `base_kernel_params`, re-run `base`, and do not reboot until the role's assertion passes. |
| kdump stopped working after dracut | dracut Conflicts with `initramfs-tools`, but `kdump-tools` still needs `/usr/sbin/mkinitramfs` and `/etc/initramfs-tools/initramfs.conf`. Reinstall `initramfs-tools-core`; never purge it. `kdump-config show` reports the state. |

## Nightly power-off

`roles/scheduled_shutdown` owns the "stop doing things" half of the daily cycle
on the cluster server (`plays/power.yml`, `hosts: server`). The role is generic:
it schedules an arbitrary list of calendar+command actions. Power-on is out of
band — BIOS RTC wake — so nothing in the repo brings the node back.

The site schedule (in `inventory/group_vars/server.yml`):
- **20:00 America/Bogota** → `k3s-killall.sh` stops k3s and its containers, leaving the PC on
- **00:00 America/Bogota** → `shutdown -h now` powers the machine off

```bash
# what is armed, and when they fire next
systemctl list-timers 'scheduled-shutdown-*'
systemd-analyze calendar "*-*-* 20:00:00 America/Bogota"
systemd-analyze calendar "*-*-* 00:00:00 America/Bogota"

# cancel tonight without touching the repo
sudo systemctl stop scheduled-shutdown-k3s-stop.timer
sudo systemctl stop scheduled-shutdown-poweroff.timer

# re-arm with the configured calendars
ansible-playbook plays/power.yml

# inspect the units
systemctl cat scheduled-shutdown-k3s-stop.timer scheduled-shutdown-k3s-stop.service
systemctl cat scheduled-shutdown-poweroff.timer scheduled-shutdown-poweroff.service
```

`Persistent=false` on purpose: a window missed while the node was off is not
replayed at boot. Setting `scheduled_shutdown_enabled: false` stops, disables and
**removes** all units — a flipped switch must not leave a live timer behind.

The k3s stop uses `k3s-killall.sh` (the documented way to stop k3s with its
containers, since `systemctl stop k3s` leaves the pods running). The power-off is
graceful (`shutdown -h now`), so k3s gets its stop timeout instead of a hard
reset; Longhorn volumes reattach and pods restart after the next boot.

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
`TimeoutStartSec` to `rustfs_start_timeout` (300 s). Restart `rustfs-ts.service` and `rustfs.service` after applying, or reboot to exercise the real boot path. Delete stale `*.bak` files in `/etc/containers/systemd`.

## Self-hosted runner node

CI's `deploy` job runs on a **self-hosted runner inside the tailnet** — the k3s
nodes are only reachable via Tailscale, so GitHub-hosted runners cannot apply
anything. The runner is a podman-compose stack on a separate tailnet node: a
`tailscale` sidecar plus the `runner` service (`containers/gh-runner/`, managed
by the `github_runner` role — same sidecar pattern as RustFS). Secrets
(`TS_AUTHKEY`, `RUNNER_TOKEN`) come from the vault into a gitignored `.env`.

The runner image (`containers/gh-runner/runner/Dockerfile`) is built FROM the
official `ghcr.io/actions/actions-runner` base (Ubuntu 22.04, .NET runtime +
ICU included — the old custom image crash-looped without libicu; the official
base resolves that). Renovate's docker manager bumps the tag. Ansible is not
baked in: CI provisions it per job from `requirements-ci.txt` (Python 3.15
venv via `actions/setup-python`).

Transport is **Tailscale SSH** — no SSH keys are mounted anywhere. Prerequisites:

- Tailscale SSH enabled on k3s-01.
- Tailnet: runner `tag:cicd`, k3s-01 `tag:node`; ssh rule `tag:cicd → tag:node` users `alpha` (ACL `tag:cicd → tag:node:*` already present).
- `alpha` has NOPASSWD sudo on k3s-01 (Ansible runs with `become: true`).

The deploy job in `ci.yml` runs `site.yml` on every push to `main` (plus
`workflow_dispatch`), labeled `homelab`, serialized by the `deploy-main`
concurrency group.

**Nightly power-off caveat:** the runner node follows the nightly power-off
pattern — while it is off, `deploy` jobs queue; they run when the node boots
again. GitHub cancels a queued job after 24 h, so re-run
(`workflow_dispatch`) if a merge went unapplied that long.

### Updating the runner image

Renovate's `dockerfile` manager bumps the `FROM` tag in
`containers/gh-runner/runner/Dockerfile`, but merging that PR does **not**
change the running container. `site.yml` deliberately does not include
`plays/github_runner.yml`: applying it runs `podman-compose down`, which kills
the very runner executing the deploy job.

So this one is manual — after the PR merges, from a laptop with the vault:

```bash
ansible-playbook plays/github_runner.yml --limit aleph
ssh alpha@aleph "sudo podman exec gh-runner_runner_1 ./bin/Runner.Listener --version"
```

The role copies the new build context and restarts `gh-runner.service`, which
runs `podman-compose up -d --build`. Do it when no job is running. The
registration survives: `.runner`/`.credentials*` live on the `runner-state`
volume, so the (usually expired) `RUNNER_TOKEN` in `.env` is only needed if
that volume is lost.

## Unattended dependency updates

Renovate is the only bot allowed to merge without a human, and only after the
required checks pass. `renovate.json` opts in per update type
(`patch`/`minor`/`digest`/`pin`/`pinDigest`); majors stay manual, and there are
two narrow exceptions: the Kubernetes `1.x → 1.y` k3s jump (treated as a
major) and the RustFS image digest (validated against backed-up data first).

Coverage note: the runner's Tailscale sidecar tag
(`github_runner_ts_image_tag`) is tracked like the RustFS sidecar, and
`k3s.orchestration` is tracked through the comment next to its commit SHA
(`git-refs` resolves tag → commit, so the PR bumps both). Both land in the
stream above: the collection bump is a minor and therefore auto-merges.

What GitHub has to enforce (repo settings, not in this repo):

- **Ruleset on `main`**: require a pull request, require the status checks
  `ansible-lint + syntax-check` and `renovate config`, block force-push and
  deletion. **Zero required approvals** — that is what lets Renovate merge on
  its own. Add `github-actions[bot]`/`renovate[bot]` to the bypass list only if
  you also allow direct pushes for them; prefer keeping the PR path for both.
- **Fork workflows**: *Require approval for all outside collaborators*.
- **`production` environment** (used by the `deploy` job): no required
  reviewers (it would block unattended deploys), deployment branches limited to
  `main`, and the `RUSTFS_*` secrets stored as **environment** secrets so they
  are only exposed to that job.

A merge to `main` triggers the deploy job, so an automated dependency bump is
applied to the cluster without human hands. That is the trade-off: the only
gates are the CI checks and `minimumReleaseAge` (3 days).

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
