# Debian 13 — Minimal Netinstall Base Setup

Minimum configuration after a clean Debian 13 (trixie) netinstall:
base system only, no desktop environment, no extra software selections.
Goal state: reachable over Tailscale, `alpha` user with passwordless sudo,
Ansible-ready.

Run every command as root or via `sudo` unless stated otherwise.

## 1. Install the base system

1. Install Debian 13 (trixie) from the netinstall image.
2. Select no desktop environment and no additional software — base system only.
3. Set the hostname.
4. Reboot when the installer finishes.

## 2. Install Tailscale

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up --auth-key=<AUTH_KEY>
sudo tailscale set --ssh
```

- `<AUTH_KEY>` is a one-off key from the tailnet admin console. Never commit
  a real key; revoke it in the console after use.
- `tailscale set --ssh` enables Tailscale SSH for the node.

## 3. Create the admin user

```bash
sudo adduser alpha
sudo usermod -aG sudo alpha
```

Accept the defaults when prompted. If `alpha` is the first regular user, it
normally receives UID 1000.

## 4. Passwordless sudo (required by Ansible)

This repo sets `become_ask_pass = False` in `ansible.cfg`, so `alpha` must
have passwordless sudo before the first playbook run:

```bash
echo 'alpha ALL=(ALL) NOPASSWD: ALL' | sudo tee /etc/sudoers.d/alpha
sudo chmod 0440 /etc/sudoers.d/alpha
sudo visudo -c
```

`visudo -c` must report that the file parses without errors. Always write
sudoers drop-ins through `tee` — never through a shell redirect under `sudo`.

If any of the following are missing on a bare netinstall, install them too
(`python3-apt` is also bootstrapped by the `base` role, so absence is not
fatal):

```bash
sudo apt update
sudo apt install -y sudo openssh-server python3 python3-apt
sudo systemctl enable --now ssh
```

## 5. SSH key from the control PC

Use the existing keypair on the Ansible control node — do not generate a new
keypair on the Debian host:

```bash
# On the control PC:
ssh-copy-id alpha@<host>
ssh alpha@<host> 'sudo -n true && echo SUDO-OK'
```

## 6. Verify from the control PC

From the repo root:

```bash
ansible all -m ping
ansible all -a 'sudo -n true'
```

Both must succeed without a password prompt.

## Resulting state

- Debian 13 (trixie), base system only — no desktop, no extra selections
- Tailscale installed, joined to the tailnet, Tailscale SSH enabled
- `alpha` user in the `sudo` group with passwordless sudo
- SSH key access from the control PC
- Ready for `ansible-playbook plays/base.yml`

Next step (cluster restore, separate procedure): see
[`migration-almalinux-debian.md`](migration-almalinux-debian.md).
