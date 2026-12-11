# Inventory

How the inventory is organized, which layer owns which variable, and where a
platform-specific value belongs. For the per-role inputs themselves see
[`roles.md`](roles.md); for day-2 commands see [`runbook.md`](runbook.md).

## Groups

The inventory is a single tree in [`../inventory/hosts.yml`](../inventory/hosts.yml).
There are no per-environment inventories yet.

| Group | Members / purpose | Consumed by |
| --- | --- | --- |
| `all` | Implicit root group. Every host inherits `group_vars/all/`. | Shared defaults for every play |
| `server` | k3s control-plane nodes (`k3s-01` today) | `k3s_server`, Cilium, Argo CD, `scheduled_shutdown` |
| `agent` | k3s worker nodes (empty today) | `k3s_agent` |
| `k3s_cluster` | Parent of `server` + `agent` | k3s prerequisites, kernel modules, Longhorn prerequisites |
| `managed_nodes` | Parent of `k3s_cluster` + `nas` | Preflight platform check and the `base` play |
| `hypervisors` | Hosts with a virtualization console (`k3s-01` today) | `cockpit`, `usb_autosuspend` |
| `nas` | Hosts that store data / run RustFS (`k3s-01` today) | `rustfs` |
| `desktop` | Hosts with the GNOME TV desktop (`k3s-01` today) | `desktop` |

`api_endpoint` is derived in `hosts.yml` from the first host in `server`, so adding a
second server does not require editing it by hand.

## Precedence

Ansible resolves variables from low to high precedence. In this repo the practical
order is:

```
role defaults  <  group_vars  <  host_vars  <  extra-vars
```

- **Role defaults** (`roles/<role>/defaults/main.yml`) are the public API. They are
  safe to override and must work on their own.
- **`group_vars`** is site/cluster policy shared by a group (`all`, `server`, `nas`, `desktop`).
- **`host_vars`** is data for one machine: hardware quirks, disk paths, kernel
  parameters.
- **Extra vars** (`-e` / `--extra-vars`) win over everything and are for one-off
  runs, not for persistent configuration.

OS-specific role implementation is a different layer: `roles/<role>/vars/<os_family>.yml`
is loaded with `ansible.builtin.include_vars` at the start of the role's tasks. That
makes it **higher precedence than inventory** (`group_vars` and `host_vars`), so it is
not a configuration surface. Only `--extra-vars` can override it. See the convention
below.

## What goes where

| Layer | Owns | Examples |
| --- | --- | --- |
| `roles/<role>/defaults/main.yml` | The role's public, distro-neutral API and safe fallbacks | `base_firewall_enabled`, `longhorn_prereqs_enabled`, empty `base_kernel_params` |
| `inventory/group_vars/all/` | Values shared by the whole deployment | k3s version, pod/service CIDRs, `tailscale_cidr`, `manage_firewall`, `base_supported_platforms` |
| `inventory/group_vars/<group>/` | Policy for one group | `scheduled_shutdown_calendar` for `server`, RustFS settings for `nas`, desktop policy notes for `desktop` |
| `inventory/host_vars/<host>.yml` | Hardware and site facts for one node | `base_kernel_params`, `tpm_unlock_*`, `longhorn_prereqs_data_path`, `usb_autosuspend_vendors` |
| `roles/<role>/vars/<os_family>.yml` | Internal distro implementation (not user configurable) | EL package names, repository URLs, GRUB paths |

A useful test: if the value would change when the same role runs on a different
machine, it belongs in `host_vars`; if it would change with the operating system, it
belongs in `vars/<os_family>.yml`; if it is a supported knob, it belongs in `defaults`.

## Current files

| File | Contents |
| --- | --- |
| [`../inventory/hosts.yml`](../inventory/hosts.yml) | Groups, `ansible_host` / `ansible_user`, derived `api_endpoint` |
| [`../inventory/group_vars/all/00-defaults.yml`](../inventory/group_vars/all/00-defaults.yml) | `k3s_version`, `k3s_pod_cidr`, `k3s_service_cidr`, `tailscale_cidr`, `manage_firewall`, `base_supported_platforms` |
| [`../inventory/group_vars/all/10-k3s.yml`](../inventory/group_vars/all/10-k3s.yml) | `server_config_yaml` (the k3s server configuration rendered into `config.yaml`) |
| [`../inventory/group_vars/all/20-tailscale.yml`](../inventory/group_vars/all/20-tailscale.yml) | `base_tailscale_advertise_routes: [192.168.2.0/24]` |
| [`../inventory/group_vars/server.yml`](../inventory/group_vars/server.yml) | `scheduled_shutdown_calendar`, `scheduled_shutdown_message` |
| [`../inventory/group_vars/desktop.yml`](../inventory/group_vars/desktop.yml) | Desktop group policy notes only (role defaults carry the values); open decisions recorded there (22:00 shutdown, TV scaling, idle-lock timeout) |
| [`../inventory/group_vars/nas/main.yml`](../inventory/group_vars/nas/main.yml) | RustFS switches |
| [`../inventory/group_vars/nas/vault.yml`](../inventory/group_vars/nas/vault.yml) | Encrypted secrets (RustFS credentials; the retired ZFS dataset key may still be present) |
| [`../inventory/host_vars/k3s-01.yml`](../inventory/host_vars/k3s-01.yml) | `base_kernel_params` (crashkernel, USB quirk, `rd.luks.uuid=luks-9a4f6b4f-…`, `rd.lvm.vg=Aleph-vg`), `longhorn_prereqs_data_path: /mnt/data`, `usb_autosuspend_vendors`, and the `tpm_unlock_*` root-LUKS keys |

The former single `group_vars/all/main.yml` no longer exists: shared defaults are
split by concern into the numbered files above so a site override is a one-file edit.

### k3s-01 boot-path variables

`k3s-01` describes its root LUKS2/LVM boot path in `host_vars`:

| Key | Value |
| --- | --- |
| `tpm_unlock_enabled` | `true` (opt in; the role default is `false`) |
| `tpm_unlock_luks_device` | `/dev/nvme0n1p3` |
| `tpm_unlock_luks_uuid` | `9a4f6b4f-6163-4d09-91a6-72e9b444207d` |
| `tpm_unlock_crypttab_name` | `nvme0n1p3_crypt` |
| `tpm_unlock_lvm_vg` | `Aleph-vg` |
| `tpm_unlock_tpm2_pcrs` | `0+7` |

`base_kernel_params` also carries the matching scoped kernel parameters
`rd.luks.uuid=luks-9a4f6b4f-6163-4d09-91a6-72e9b444207d` and
`rd.lvm.vg=Aleph-vg`. Unscoped `rd.luks=1`/`rd.auto` are intentionally absent:
they would also attempt the `mnt-data` volume and Longhorn PVC devices.

## Platform contract

`base_supported_platforms` in `group_vars/all/00-defaults.yml` is the single source of
truth for the distribution check:

```yaml
base_supported_platforms:
  RedHat:
    - "9"
    - "10"
  Debian:
    - "13"
```

The keys are Ansible `ansible_facts['os_family']` values and the values are the
supported `ansible_facts['distribution_major_version']` strings. Both
[`../plays/preflight.yml`](../plays/preflight.yml) and `roles/base` assert against this
map instead of hardcoding a distribution. Preflight also requires a non-empty `server`
group and `service_mgr == systemd`.

The site-wide targets are the `RedHat` family (EL9/EL10) and Debian 13
(trixie). Adding another distribution is a data change **plus** an
implementation change:

1. Add the family and versions to `base_supported_platforms`.
2. Add `roles/<role>/vars/<os_family>.yml` for every role with OS logic (`base`,
   `k3s_prereqs`, `longhorn_prereqs`, `cockpit`, `rustfs`).
3. Validate packages, repositories, service names, paths, and the platform-specific
   asserts on a real host, then extend CI.

Adding a map entry alone is not support: a family without a matching
`vars/<os_family>.yml` fails when the role loads it. Debian 13 ships both the
site-wide `base` path and the role-specific data listed under
[`vars/<os_family>.yml`](#varsos_familyyml-convention).

## `vars/<os_family>.yml` convention

Roles that install packages or manage OS services keep their distro details in
`roles/<role>/vars/<os_family>.yml`:

- the file is loaded with `ansible.builtin.include_vars: "{{ ansible_facts['os_family'] }}.yml"`
  at the beginning of `tasks/main.yml`, before any task consumes the values;
- `defaults/main.yml` stays the public API and keeps distro-neutral switches;
- because `include_vars` outranks inventory, these values are implementation, not
  knobs. Override the public default instead of the `vars/` file.

Both `RedHat.yml` and `Debian.yml` are provided for `base`, `k3s_prereqs`,
`longhorn_prereqs`, `cockpit`, and `rustfs`; `tpm_unlock` and `desktop` are Debian 13 only and
ship only `vars/Debian.yml`. Debian runs with
`APT::Install-Recommends "false"` and `APT::Install-Suggests "false"` written by
`base`, so a component Debian only lists as `Recommends` must be named explicitly
in `Debian.yml`.

## Vault

`inventory/group_vars/nas/vault.yml` is encrypted with Ansible Vault, so any command
that parses the inventory needs the password:

```bash
ansible-inventory --list --ask-vault-pass
# or, in automation:
ansible-inventory --list --vault-password-file ~/.ansible/vault-pass
```

Keep the Vault password out of the repo and out of `group_vars`. The encrypted file can
be committed; a plaintext copy must never be.
