# OS Migration: AlmaLinux → Debian 13 (single-node k3s-01)

Clean OS reinstall on the same hardware — no in-place upgrade. The preserved
state is: node `aleph`, LAN `192.168.2.201`, Tailscale `100.96.189.24`, and the
LUKS-encrypted data disk at `/mnt/data` (Longhorn replicas, personal dirs, and
the migration backup itself). Root and `/home` are reformatted; everything else
is restored from the backup taken before the install.

> **This is the single canonical migration document** (living checklist +
> problems log). It replaces the former Spanish migration notes and backup
> doc, removed 2026-12-10 after merging. Mirrors:
> `/mnt/data/backups/migration-almalinux-debian.md` on the node and
> `~/aleph-backup-offhost/migration-almalinux-debian.md` on the
> control PC. The repo copy wins.

## Phase 0 — Backup planning (before touching the installer) — DONE 2026-12-10

Audit first, read-only: OS, volumes, sizes, services, timers. Two facts drive
the whole plan:

- **`/mnt/data` is Longhorn's data path, not the k3s datastore.** k3s uses
  embedded etcd at `/var/lib/rancher/k3s/server/db/`. Restoring etcd + the
  original node token is what brings the cluster (including Longhorn's CRs)
  back; the replicas on the preserved disk then reattach by `diskUUID`.
- **RustFS has no whole-data native backup.** `rc admin iam/bucket-metadata
  export` covers only IAM/metadata/config. Data moves only over the S3 API
  (loses version history) or as a cold filesystem copy. For a single-volume
  deployment that will be reformatted, the cold copy is the safe option.

### Backup inventory (`/mnt/data/backups/`, 35 G)

| Piece | Action |
|---|---|
| k3s etcd | Fresh `k3s etcd-snapshot save --name pre-debian-20261210` (`pre-debian-20261210-aleph-1796952315`, 139 M, md5 `e3c5f16d1740bbc78168b7f65a0179cd` verified in origin, backup, cold copy and off-host) + `token` (cluster token — required with the snapshot to decrypt `secrets-encryption`/CA) + `etc-rancher-k3s/` (`config.yaml`, `k3s.yaml`, `k3s-copy.yaml`) + `manifests/` + `node/password` + `server-tls-cred/{tls,cred}/` + `kubeconfig-ansible` + `server-cold/` (full cold copy of `/var/lib/rancher/k3s/server/` with k3s stopped; `agent/` 35 G excluded — re-downloadable cache) → `backups/k3s/` (1.4 G). Source version **k3s v1.36.5+k3s1**, embedded etcd (`cluster-init: true`), no `--data-dir` |
| RustFS `/home/rustfs` (33 G) | Cold copy, 2 passes + final post-killall delta (RustFS stopped; dry-run empty at seal): `home-rustfs/` = full `/home/rustfs/` (`rsync -aHAX --numeric-ids`): `data/` (`.rustfs.sys`, `cnpg-db-backups` 7 G, `velero-homelab` 26 G, `loki` 617 M, `terraform-homelab`, `secrets-homelab`, `longhorn-homelab`; owner `10001:10001` preserved), `config/serve.json`, `ts-state/` (sidecar Tailscale state — **restored**, see below); `etc-rustfs/` (`rustfs.env`, `rustfs-tailscale.env`, 0600, secrets); `quadlet/` units → `backups/rustfs-cold/`. Source image `docker.io/rustfs/rustfs:latest` digest `sha256:ed9210d6…` — **pinned in the repo before `nas.yml`** (`inventory/group_vars/nas/main.yml`) because `latest` may bring another data format. No `rc` CLI on the host; IAM/metadata live inside `data/.rustfs.sys`. Restarted `healthy` after the cold copy |
| LUKS `/mnt/data` | Disk preserved (never formatted; UUID `8125bc31-…`, XFS `8f4123de-…`); keyfile copied **off-host** to the control PC (md5 `2406084f…` identical in origin/backup/PC; PC copy mode 0644 by operator decision 2026-12-10) — never commit it. `crypttab`/`fstab` reference copies in `backups/luks/` |
| Small configs | `/etc/rustfs/*.env`, quadlet units, `serve.json`, NM connections (historical AlmaLinux reference), Cilium sysctl override → `etc-extra/` in the backup. Host Tailscale state (`etc-extra/tailscale-host/`) was copied but is **NOT restored** (operator decision 2026-12-10): the host re-authenticated on Debian with the same IP `100.96.189.24`; the copy stays as reference only. The RustFS sidecar's `ts-state/` **IS restored** with the data `rsync` and keeps its IP/Serve |
| Off-host copy | `k3s/` bundle (1.4 G) + `etc-rustfs/` + `etc-extra/` + this doc synced to the control PC (`~/aleph-backup-offhost/`) — a backup that only lives on the disk being preserved is a single point of failure. `longhorn-disk.cfg` not included: it lives on the preserved disk itself (`diskUUID 529f87f6-…`) |
| `scheduled-shutdown.timer` | Disabled for the migration window; the `power` play re-creates it at the end |

Explicitly excluded (operator decision): the `Truenas` libvirt VM on the root
LVM (lost with the reinstall), `agent/` and `.rancher` caches. Personal dirs
on the preserved disk (`Maria/` 7.8 G, `seom/` 30 G) and Longhorn `replicas/`
(96 G) stay in place untouched.

Two traps found during planning/execution:

- **Stopping `k3s.service` does not stop the pods** (`KillMode=process`): orphan
  containerd shims keep writing (Velero, Loki, Longhorn). Seal sequence is:
  stop k3s → `k3s-killall.sh` → verify zero shims → snapshot/copy → stop RustFS
  → delta `rsync` dry-run empty. (See Problems §1.)
- **`rustfs:latest` must be pinned** before restore
  (`rustfs_image: docker.io/rustfs/rustfs@sha256:ed9210d6…`), or a newer image
  may not read the cold-copied data layout.

## Phase 1 — Directory restore on the fresh Debian install — DONE

Base install first: [`debian-minimal-install.md`](debian-minimal-install.md)
(hostname lowercase `aleph`, `alpha` + passwordless sudo, Tailscale joined —
same IP `100.96.189.24`, so no inventory changes needed). Host Tailscale state
from the backup was **not** restored (see Phase 0).

### 1a. Mount the encrypted data disk

```bash
# Keyfile comes from the off-host copy; install it root-only, never print it.
sudo install -o root -g root -m 0600 <keyfile> /etc/luks-keys/luks-<luks-uuid>
echo 'mnt-data UUID=<luks-uuid> /etc/luks-keys/luks-<luks-uuid> luks' | sudo tee -a /etc/crypttab
sudo cryptsetup open /dev/sda1 mnt-data --key-file=/etc/luks-keys/luks-<luks-uuid>
echo 'UUID=<xfs-uuid> /mnt/data xfs defaults 0 2' | sudo tee -a /etc/fstab
sudo mount /mnt/data
```

Verified: snapshot md5 matches, `longhorn-disk.cfg` `diskUUID` unchanged,
`replicas/` present, and auto-mount via crypttab/fstab confirmed after reboot.

### 1b. Network: static LAN IP, from the console

Debian ifupdown: the installer stanza (`allow-hotplug eno1` + DHCP) in
`/etc/network/interfaces` is replaced by `/etc/network/interfaces.d/eno1`:

```
auto eno1
iface eno1 inet static
	address 192.168.2.201/24
	gateway 192.168.2.1
	dns-nameservers 1.1.1.1
```

Validate with `ifquery`/`ifup --no-act`; apply from the **console** — cycling
the only link over SSH cuts management (see runbook, "Changing the network
over SSH", and Problems §3). Long-term, the `cilium` role owns this file
(`cilium_uplink_*` vars) and applies hot-only; Cilium runs with
`devices: "eno1"` (no bridge — that was an AlmaLinux/NetworkManager artifact).
Applied at the console 2026-12-10; identical to the role's output (idempotent).
After the Phase-2 reboot, `eno1` carries only `192.168.2.201/24` (the residual
DHCP `.15` secondary did not survive reboot).

### 1c. `/home` on the root filesystem

No dedicated filesystem: the RustFS role's old assert was an AlmaLinux-era
limitation and was removed (it now only requires xfs/ext4). An interim
`/srv/home → /home` bind mount used early in the migration was reverted with
`umount --lazy` + merge copy — see runbook, "Reverting an interim `/home`
bind mount" (and Problems §2). Pre-bind copies remain at `/root/home-tmp/` and
`/srv/home/` until the operator confirms deletion.

## Phase 2 — Ansible (from the control PC, repo root) — IN PROGRESS

Restore data **while the services are stopped**, then start them — the reverse
of the backup. On fresh Debian nothing runs yet, and none of the plays contain
the data restore (no `rsync`/`cluster-reset` in plays/roles, by design): the
rsync and the cluster-reset below are manual steps.

```bash
ansible-playbook plays/base.yml --ask-vault-pass   # operator types the vault password
# reboot if the role reports it required, then continue below
sudo rsync -aHAX --numeric-ids /mnt/data/backups/rustfs-cold/home-rustfs/ /home/rustfs/
sudo rsync -aHAX --numeric-ids /mnt/data/backups/rustfs-cold/etc-rustfs/ /etc/rustfs/
ansible-playbook plays/nas.yml --ask-vault-pass    # pinned rustfs image; verify podman healthy

# Install k3s WITHOUT starting it (SKIP_START, v1.36.5+k3s1), place snapshot +
# config + ORIGINAL token value, then cluster-reset, only then start:
#   k3s server --cluster-reset --cluster-reset-restore-path=<snapshot> --token=<ORIGINAL token value>
#   systemctl start k3s
ansible-playbook plays/k3s.yml --ask-vault-pass

ansible-playbook site.yml --ask-vault-pass
```

(`~/.ansible/vault-pass` does not exist on the control PC — the operator runs
with `--ask-vault-pass` interactively; first `base.yml` attempt without it
failed `EXIT=4` "no vault secrets found" and touched nothing. If a role reports
**reboot required** — kernel params — reboot by hand; nothing reboots itself.)

### Progress checklist

- [x] `plays/base.yml` — first attempt failed on vault (above); with
      `--ask-vault-pass`: `ok=49 changed=5 failed=0`. Kernel params written to
      GRUB (`crashkernel=512M,high`, `crashkernel=0,low`,
      `usbcore.quirks=0bda:9201:k`), kdump installed/enabled, journald
      persistent, firewalld + Tailscale port open, time sync on.
- [x] Reboot performed (30 s downtime); verified back with same hostname, LAN
      and Tailscale IPs, `/mnt/data` auto-mounted, params active in
      `/proc/cmdline`. Still open: `kexec_crash_size` reads 0 (Problems §6).
- [ ] Re-run `plays/base.yml` (idempotency check; expected `changed=0`).
- [x] Cilium sysctl override (`99-zzz-override_cilium.conf`) present in
      `/etc/sysctl.d/` on the node.
- [x] RustFS data restore: `rsync` had to be installed on the target first
      (`apt install rsync` 3.5.0 — not in the base role; Problems §5). Data +
      `/etc/rustfs/*.env` rsynced and verified: 34 G in `/home/rustfs`,
      `data/.rustfs.sys` (19 M) + all 6 buckets present, `config/serve.json`
      (479 B, `1000:1000`), `ts-state/tailscaled.state` present, envs 0600.
- [x] `plays/nas.yml` (operator vault password; pinned image): first run
      deployed podman + Quadlets but failed starting RustFS (Problems §9).
      After the §9 fixes the stack was started and verified: `podman ps`
      shows `rustfs` (healthy, pinned digest `ed9210d6…`) and `rustfs-ts`
      (healthy); `serve.json`/`ts-state` restored with the data (sidecar
      keeps its IP/Serve). Operator re-runs `nas.yml` for convergence
      Operator re-ran `nas.yml` to convergence (ok=18, changed=1 — only
      `rustfs.pod` converged; repo templates now match the deployed files).
      RustFS console verified listening on the sidecar: `:9001` health 200.
- [x] k3s install `INSTALL_K3S_SKIP_START=true` (v1.36.5+k3s1) — no service start.
- [x] Copy snapshot `pre-debian-20261210-aleph-1796952315` to
      `/var/lib/rancher/k3s/server/db/snapshots/` (md5
      `e3c5f16d1740bbc78168b7f65a0179cd` verified in place); restore
      `config.yaml` (0600), `cred/` (incl. `encryption-config.json`) and
      `tls/` from `server-cold/`, and the token **value**
      (`--token=<value>`, never printed).
- [x] `k3s server --cluster-reset --cluster-reset-restore-path=<snapshot> --token=<value>`
      → `systemctl start k3s`: etcd restored (rev 38360136), node `aleph`
      **Ready** on Debian 13 (same identity/IPs, 68d objects preserved);
      pods rescheduling (image pull on fresh agent). ⚠️ **Trap cleared:**
      only now is it safe to run `plays/k3s.yml`.
- [x] `plays/k3s.yml` complete (ok=96 changed=7 failed=0): Cilium installed/
      upgraded by Helm (`devices: eno1`, agent 1/1 Running, 0 restarts),
      Argo CD release ok, rancher-webhook endpoints healthy.
- [x] Full `site.yml` complete (ok=207 changed=21 failed=0 skipped=46):
      base → k3s → virtualization → nas → power. The `power` play re-armed
      `scheduled-shutdown.timer` (enabled+active; next run 2026-12-11 22:00 -05).
- [ ] Verification below (runbook checklist).
- [ ] Delete interim copies (`/root/home-tmp/`, `/srv/home/`) only on operator OK.
      Backups are deleted by the operator, days later, as rollback.

> **TPM2 root unlock (Debian 13).** Debian's initramfs-tools route ignores
> `tpm2-device=` in crypttab: `cryptsetup-initramfs` drops unknown options, so
> the root volume would still prompt for a passphrase. TPM2 unlock therefore
> uses dracut (the `tpm_unlock` role), which keeps the option in the initramfs
> crypttab and pulls in `systemd-cryptsetup`/`tpm2-tss`. It is opt-in and the
> token is enrolled manually; see
> [`runbook.md`](runbook.md#tpm2-unlock-of-the-root-luks-volume).

## Problems encountered

1. **Orphan pods after `systemctl stop k3s` (AlmaLinux backup).** `KillMode=process`
   left ~87 containerd shims (Velero, Longhorn, Cilium…) writing ~25 min after
   the etcd snapshot — replica data newer than the snapshot CRs. Fixed with
   `k3s-killall.sh`; RustFS re-sealed afterwards (stop → delta → dry-run empty →
   restart). Lesson: "writers frozen" must be verified (zero shims), not assumed
   from the unit state.
2. **`/home` bind-mount revert deleted live content (once).** An early revert
   attempt ran `rm -rf` under a still-live bind mount, deleting `/srv/home/`
   content; recovered from the pre-bind copies in `/root/home-tmp/` (installer
   skeletons only — no `.ssh` existed pre-bind either; auth is via agent).
   Successful retry: `umount --lazy` → verify `findmnt` shows rootfs → merge-only
   `cp -a` → kill only the confirmed stale shell → fresh-SSH test. Full procedure
   in runbook, "Reverting an interim `/home` bind mount".
3. **Network outage during restore.** Rewriting `/etc/network/interfaces` with
   a new bridge0 and running `ifdown eno1; ifup bridge0` over SSH dropped the
   only link (LAN and Tailscale share the NIC) and hung. Recovered at the
   console with the researched static `interfaces.d/eno1` config (Phase 1b) —
   which is exactly what the `cilium` role now manages hot-only, never cycling
   the link over SSH. Full procedure in runbook, "Changing the network over SSH".
   The repo was adapted to Debian (static `eno1`, no bridge/NM) rather than the
   reverse, per operator direction.
4. **Vault password has no file.** `~/.ansible/vault-pass` (cited in
   `docs/inventory.md`) never existed on the control PC; plays fail decrypt
   without it. Operator enters it interactively (`--ask-vault-pass`) and did
   not need it memorized/filed — failed attempts are harmless retries.
5. **`rsync` missing on fresh Debian.** Not installed by the base role; the
   RustFS restore initially failed `sudo: rsync: command not found`. Installed
   via `apt` on the target (same tool/flags as the backup).
6. **`kexec_crash_size` = 0 after reboot (open, non-blocking).** The role's
   managed params are active in `/proc/cmdline`, but the Debian installer's
   trailing `crashkernel=512M-:192M` also sits there and kdump did not arm
   (`kdump-tools` reads it as no crash memory). Does not affect the restore;
   fix later by removing/reordering the installer default and re-running base.
7. **Tailscale subnet route unapproved.** `base.yml` reports the node
   advertises `192.168.2.0/24` to the tailnet but it is still unapproved (no
   traffic yet) — approve in the Tailscale admin console or via an
   `autoApprovers` rule. Direct peer access to `100.96.189.24` works regardless;
   the role never edits tailnet policy.
8. **`containers-common` does not exist in trixie.** First `nas.yml` run
   failed at *Install Podman*: the Debian vars listed `containers-common`
   (an AlmaLinux-era name), but trixie has no such package — podman Depends
   on `golang-github-containers-common` instead, pulled in automatically.
   Fixed by removing it from `roles/rustfs/vars/Debian.yml`. The host already
   installs with `APT::Install-Recommends/Suggests "false"` (deployed by the
   `base` role to `/etc/apt/apt.conf.d/99norecommends`), so podman only gets
   its hard `Depends` — the rootless `Recommends` (uidmap, slirp4netns,
   passt…) correctly stay out for this rootful Quadlet stack.
9. **Quadlet pod would not generate/start on trixie podman 5.4.2.** Second
    `nas.yml` run deployed the units, then failed: `Unit rustfs-pod.service
    not found`. Diagnosed with the documented
    `podman-system-generator -dryrun`: it exited 1 with `unsupported key
    'HostName' in group 'Pod'` — podman 5.4's quadlet has no `HostName` key
    in `[Pod]` (upstream issue #25639; current docs list it, 5.4 does not),
    so no pod unit was generated while both containers `BindsTo` it. Fix:
    hostname moved to the documented per-container `HostName=` key in both
    `.container` files (podman docs, `podman-container.unit(5)`), removed
    from the `.pod`. Retest exposed a second gap: `podman pod create` failed
    building the pause image — `catatonit: executable file not found`.
    `catatonit` is only a *Recommends* of podman, so the global
    no-recommends config (§8) left it out; it is now listed explicitly in
    `vars/Debian.yml`. Verified: dryrun exit 0 with `rustfs-pod.service`
    generated; pod Running, `rustfs-ts` healthy, `rustfs` healthy.
10. **`plays/k3s.yml` failed at *Run K3s install script*:** `No such file or
    directory: /usr/local/bin/k3s-install.sh` (collection
    `k3s.orchestration.k3s_server`, tasks/main.yml:103). Root cause read in
    the role source: the script is only downloaded when k3s is missing or
    older than `k3s_version` (lines 82-95), but the run task is
    unconditional (line 103). The manual pre-install for the
    `cluster-reset` (same version, pipe from get.k3s.io) satisfied the
    version check yet never left the script on disk. Immediate fix on the
    host (one-off, before the guard existed): fetch `https://get.k3s.io/`
    to `/usr/local/bin/k3s-install.sh` (root:root, `0755`, 38,722 B),
    exactly as the role's own `get_url` would. Safe on re-run: the role
    executes it with `INSTALL_K3S_SKIP_DOWNLOAD=true` (version already
    matches) and `INSTALL_K3S_SKIP_START=true`, so it only rewrites the
    unit and does not disturb the restored cluster. **Operator rule,
    recorded 2026-12-10: installs stay Ansible-managed — never fetch or
    execute installers ad hoc on the host.** Durable guard added to
    `plays/k3s.yml` (server play `pre_tasks`): `stat` on
    `/usr/local/bin/k3s-install.sh` (registered `k3s_install_script`),
    then `get_url` from `https://get.k3s.io/` to that path (owner root,
    group root, mode `0755`) **only when the file is missing**, before
    the collection role runs. A comment in the play explains the
    collection gap and the `cluster-reset` pre-seed scenario so the
    guard is not "cleaned up" later. The manual `SKIP_START` pre-install
    itself remains necessary for the restore sequence (the role has no
    snapshot/`cluster-reset` sequencing and must not run before the
    snapshot is placed — see Phase 2 trap); only the script provisioning
    moved under Ansible.
11. **Control node missing Python `netaddr`:** on the `k3s.yml` re-run,
    after the install script ran and the service restarted cleanly, the
    play failed at *Change server address in kubeconfig on control node*
    (collection `k3s_server`, tasks/main.yml:217, delegated to localhost):
    the `ansible.utils.ipwrap` filter needs the `netaddr` Python library,
    absent from the controller's Python 3.14. Aleph unaffected — verified
    `k3s active`, node `aleph Ready` (68d). pip install is blocked by
    PEP 668 (externally managed environment on Arch); correct fix is the
    distro package: `sudo pacman -S python-netaddr` on the control node
    (operator-run, sudo interactive), then re-run `plays/k3s.yml` — all
    tasks before the failure already converged, so the re-run is
    idempotent. Dependency now noted in `requirements.yml` above
    `ansible.utils`.
12. **`systemd-sysctl` not in PATH (Debian):** the `netaddr` fix landed
    first (operator installed `python-netaddr` 1.3.0-2 via pacman; the
    `k3s_server` play then completed fully — kubeconfig rewritten,
    config root-only — and the Cilium uplink tasks converged:
    `interfaces.d` written, default route pointed). The play then failed
    at *Apply the accept_local sysctl now* (`roles/cilium`, bare
    `systemd-sysctl`): Errno 2. Verified on Aleph: the binary exists at
    `/usr/lib/systemd/systemd-sysctl` (systemd 257.13; no separate
    `systemd-sysctl` apt package in trixie) but `/usr/lib/systemd` is not
    in PATH — the bare name only ever worked on AlmaLinux via `/usr/sbin`.
    systemd's own service invokes the absolute libexec path
    (`systemd-sysctl.service(8)` ExecStart). Fix in the role: absolute
    `/usr/lib/systemd/systemd-sysctl`, and the task now always runs
    (idempotent) with `changed_when` following the copy task, so a failed
    apply is retried on re-run instead of skipped once the file reports
    `ok`. Syntax-check EXIT=0.
13. **PyYAML missing on the target interpreter:** with §12 landed, the Cilium
    play failed at *Make sure the Cilium chart repository is registered*
    (`community.general.helm_repository`): `Failed to import the required
    Python library (yaml)` on Aleph's `/usr/bin/python3.13`. Verified:
    `import yaml` fails, `python3-yaml` 6.0.2-1+b2 available but not
    installed. AlmaLinux masked this because EL's `python3-firewall` depends
    on PyYAML; Debian's does not. Fix in `roles/base/vars/Debian.yml`:
    `python3-yaml` added to `base_packages` (same layer as the existing
    `python3-firewall`/`python3-apt` remote-module bindings; also covers
    `kubernetes.core.*` modules in later plays). Operator re-runs
    `plays/base.yml` (installs just that package), then `plays/k3s.yml`.
14. **Chicken-and-egg: restored Cilium demanded the missing `bridge0`, and
    the Rancher webhook needed Cilium to have endpoints:** with §13 landed,
    Helm failed at *Install or upgrade the Cilium release*:
    `failed calling webhook "rancher.cattle.io.secrets": ... no endpoints
    available for service "rancher-webhook"`. Diagnosis on the restored
    cluster: the pre-migration DaemonSet's ConfigMap still carried
    `devices: bridge0` (AlmaLinux/NetworkManager artifact, removed by the
    Debian adaptation of `values/cilium/values.yaml`), so the restored
    `cilium-agent` CrashLoopBackOff'd — §9-class fatal on trixie per its
    logs: `unable to determine direct routing device. Use
    --direct-routing-device to specify it` (host has no `bridge0`; `eno1`
    carries the node IP). Without a working CNI, pods stayed
    `ContainerCreating` with no IP — including `rancher-webhook`, hence no
    endpoints, hence Helm could not create secrets either. Breaking the
    cycle (one-off, documented; the durable value already lives in the
    repo/`values.yaml` and Helm re-applies it on the re-run): patch the
    live ConfigMap to the repo intent
    (`kubectl patch cm cilium-config -n kube-system --type merge
    -p '{"data":{"devices":"eno1"}}'`), `kubectl rollout restart
    ds/cilium` → agent `1/1 Running`; delete the stuck pre-CNI webhook pod
    (no podIP) so its Deployment recreates it → `1/1 Running`, endpoints
    `10.42.0.24:9443`. Lesson: when restoring etcd state onto a network
    model that changed (bridge → direct NIC), align the *restored*
    ConfigMaps with the new values before expecting Helm to converge.

## Verification (per `docs/runbook.md`)

- [x] `kubectl get nodes` → `aleph Ready control-plane,etcd` (verified live
      2026-12-10/11; Rancher dashboard screenshot below).
- [x] Longhorn: 12 volumes `healthy`, 0 Degraded/Fault/Detached (operator
      screenshot 2026-12-11 below; live CLI: 12 volumes `attached`); disk
      adopted via `longhorn-disk.cfg` diskUUID. The §1 divergence watch did
      not materialize as faults — applications read their PVCs (Nextcloud
      screenshot). First post-restore recurring snapshot / Velero-cleanup
      job runs failed during the no-CNI window; their next runs Completed.
- [x] Cilium healthy (agent `1/1`, 0 restarts, `devices=eno1`), Gateway
      reachable (portal/Longhorn/Rancher/Nextcloud UIs load through it),
      ArgoCD: **15 applications Synced + Healthy, 0 OutOfSync/Degraded**
      (screenshot below).
- [x] `lsmod`: `br_netfilter`, `overlay`, `iscsi_tcp`, `dm_crypt` — all four
      loaded on Aleph (verified live 2026-12-11; `overlay` with container
      holders, `iscsi_tcp` backing Longhorn volumes).
- [x] RustFS buckets readable: `cnpg-db-backups`, `velero-homelab`, `loki`,
      `terraform-homelab`, `secrets-homelab`, `longhorn-homelab`. Writer
      probe 2026-12-11: Velero `kopia-maintain` jobs (cnpg-system, homepage,
      immich, nextcloud, valkey, cattle-fleet-system) **Completed** against
      the restored RustFS minutes after the restore — writers are writing.
- [x] RustFS console evidence (2026-12-10, operator screenshot of the restored
      sidecar console on `:9001`): login works and all six buckets are listed
      with their pre-migration creation dates and object counts/sizes —
      `cnpg-db-backups` 999 / 7.1 GiB, `velero-homelab` 3844 / 25.2 GiB,
      `loki` 19,439 / 555.7 MiB, `terraform-homelab` 2 / 40.9 MiB,
      `secrets-homelab` 1 / 189 B, `longhorn-homelab` 0 / 0 B. Data and IAM
      metadata survived the cold restore.

  ![RustFS console after the Debian restore: all six buckets listed with object counts and sizes](assets/rustfs-console-after-restore.png)

### Post-restore application evidence (2026-12-11)

Operator screenshots taken minutes after `plays/k3s.yml` converged,
corroborated by live CLI checks on Aleph the same night (node Ready;
84 Running / 13 Completed pods with no CrashLoopBackOff/Error pods;
Cilium agent `1/1`, 0 restarts):

- [x] Homelab portal loads with live cluster/`aleph` stats and every service
      tile answering through the Gateway (ArgoCD, Grafana, Prometheus,
      Hubble, Longhorn, RustFS Console, Rancher, Immich, Nextcloud).
      Cosmetic follow-up: the Infrastructure tile still reads "AlmaLinux 10"
      (static homepage text owned by gitops-platform, not this repo).

  ![Homelab portal after the restore: live cluster stats and all service tiles](assets/homelab-portal-after-restore.png)

- [x] ArgoCD summary: **15 applications, 15 Synced, 15 Healthy**, 0
      OutOfSync/Degraded/Missing, 1 cluster, 14 namespaces.

  ![ArgoCD after the restore: 15 applications Synced and Healthy](assets/argocd-15-healthy-after-restore.png)

- [x] Grafana Node Exporter dashboard (instance `192.168.2.201:9100`):
      Prometheus scrapes flowing — Load Average/Memory/Disk panels live
      (memory 65.8%; load settling down from the post-restore spike). The
      CPU Usage panel's "No data" is a dashboard-query gap; node metrics
      themselves flow.

  ![Grafana Node Exporter after the restore: Prometheus scraping 192.168.2.201:9100](assets/grafana-node-exporter-after-restore.png)

- [x] Longhorn dashboard: **12 volumes Healthy**, 0 Degraded/Fault/Detached;
      466 GiB disk adopted, 130 GiB used / 292 GiB schedulable; node
      Schedulable.

  ![Longhorn dashboard after the restore: 12 volumes Healthy](assets/longhorn-12-volumes-healthy-after-restore.png)

- [x] Nextcloud serving the restored PVC data (operator dashboard with
      files from before the migration).

  ![Nextcloud after the restore: dashboard serving restored files](assets/nextcloud-after-restore.png)

- [x] Rancher Cluster Dashboard: K3s `v1.36.5+k3s1`, 1 node Active,
      21 deployments Active, Etcd/Scheduler/Controller Manager/Fleet all
      green. Its "Other, Unhealthy Workloads: Jobs 1" flag corresponds to
      the first-run recurring jobs that failed during the no-CNI window
      (see the Longhorn item above); their next runs Completed.

  ![Rancher Cluster Dashboard after the restore: node and deployments Active, control plane green](assets/rancher-cluster-dashboard-after-restore.png)
- [x] `scheduled-shutdown.timer` re-armed by `plays/power.yml` (22:00
      America/Bogota) — verified enabled+active after `site.yml`,
      `list-timers` next: 2026-12-11 22:00:00 -05.
- [x] Storage sanity (2026-12-11): `sdb`–`sdm` `IET VIRTUAL-DISK`
      (`beaf11`…`beaf121`) are the 12 Longhorn volume frontends over iSCSI
      (`iscsiadm`: 12 sessions `iqn.2019-10.io.longhorn:pvc-*`, devices under
      `/dev/longhorn/`, mounted at kubelet CSI paths) — **not** `/home` bind
      residue; `findmnt -T /home` = `Aleph--vg-root` ext4, no bind.
- [ ] Rollback window: keep `/mnt/data/backups/` intact for days before the
      operator deletes it.
