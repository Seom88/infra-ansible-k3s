"""Offline structural tests for the Ansible repository.

These tests do not contact a managed node and do not need any vault secret.
They only parse the YAML that is safe to read and assert the wiring between
site.yml, plays/ and roles/.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
PLAYS_DIR = REPO_ROOT / "plays"
ROLES_DIR = REPO_ROOT / "roles"
INVENTORY_FILE = REPO_ROOT / "inventory" / "hosts.yml"
SITE_FILE = REPO_ROOT / "site.yml"

IMPORT_PLAYBOOK_KEYS = ("import_playbook", "ansible.builtin.import_playbook")


def load_yaml(path: Path):
    """Parse a YAML file with safe_load; never resolves any Ansible template."""
    with path.open(encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def iter_plays(path: Path):
    """Yield every play mapping from a playbook file."""
    data = load_yaml(path)
    assert isinstance(data, list), f"{path} must contain a list of plays"
    for index, play in enumerate(data):
        assert isinstance(play, dict), f"{path} play #{index} is not a mapping"
        yield play


def iter_role_names(path: Path):
    """Yield local role names referenced by a playbook.

    Collection roles (``namespace.collection.role``) are ignored here: their
    source is requirements.yml and they are not expected under roles/.
    """
    for play in iter_plays(path):
        for entry in play.get("roles", []) or []:
            if isinstance(entry, str):
                name = entry
            elif isinstance(entry, dict):
                name = entry.get("role")
            else:
                pytest.fail(f"{path}: unsupported role entry {entry!r}")

            assert name, f"{path}: role entry without a role name: {entry!r}"
            if "." in name:
                # Collection role installed by ansible-galaxy, not local.
                continue
            yield name


def iter_imported_playbooks(path: Path):
    """Yield the relative path of every imported playbook."""
    for play in iter_plays(path):
        for key in IMPORT_PLAYBOOK_KEYS:
            if key in play:
                value = play[key]
                assert isinstance(value, str), (
                    f"{path}: {key} must be a relative path, got {value!r}"
                )
                yield value


def find_group(groups, name):
    """Find a group in an Ansible inventory tree, however deeply nested."""
    if not isinstance(groups, dict):
        return None
    if name in groups:
        return groups[name]
    for group in groups.values():
        if isinstance(group, dict):
            found = find_group(group.get("children", {}), name)
            if found is not None:
                return found
    return None


def test_inventory_parses_without_vault():
    """inventory/hosts.yml must stay readable without decrypting vault files."""
    data = load_yaml(INVENTORY_FILE)

    assert isinstance(data, dict), "inventory must be a mapping"
    assert "all" in data, "inventory must define the 'all' group"
    all_group = data["all"]
    assert isinstance(all_group, dict), "'all' must be a mapping"
    assert "children" in all_group, "'all' must declare children groups"

    children = all_group["children"]
    assert isinstance(children, dict), "'all.children' must be a mapping"
    assert "k3s_cluster" in children, "inventory must define 'k3s_cluster'"

    # `server` is nested under k3s_cluster in this inventory, so walk the
    # tree instead of assuming it is a top-level child of `all`.
    server = find_group(children, "server")
    assert server is not None, "inventory must define the 'server' group"
    assert server.get("hosts"), "the 'server' group must contain at least one host"


def test_every_local_role_referenced_by_plays_exists():
    """Every local role referenced from plays/*.yml must exist in roles/."""
    missing: list[str] = []

    for playbook in sorted(PLAYS_DIR.glob("*.yml")):
        for role in iter_role_names(playbook):
            role_dir = ROLES_DIR / role
            if not role_dir.is_dir():
                missing.append(f"{playbook.relative_to(REPO_ROOT)} -> {role}")

    assert not missing, "roles referenced by plays but missing in roles/:\n" + "\n".join(
        missing
    )


def test_site_yml_imports_existing_playbooks():
    """site.yml may only import playbooks that exist on disk."""
    imported = list(iter_imported_playbooks(SITE_FILE))
    assert imported, "site.yml imports no playbooks"

    missing = [ref for ref in imported if not (REPO_ROOT / ref).is_file()]
    assert not missing, "site.yml imports missing playbooks:\n" + "\n".join(missing)


def test_verify_play_derives_node_name_and_role_defaults():
    """plays/verify.yml must not hardcode the inventory alias as node name.

    The real k3s node name follows the node hostname (e.g. `aleph`), not the
    inventory alias (`k3s-01`), and expected modules/sysctls/names must be
    derived from the role defaults so the two places cannot drift.
    """
    text = (PLAYS_DIR / "verify.yml").read_text(encoding="utf-8")
    play = next(iter_plays(PLAYS_DIR / "verify.yml"))

    assert play.get("gather_facts") is False
    assert 'verify_node_name: "{{ inventory_hostname }}"' not in text
    assert "cmd: hostname" in text
    assert "verify_kernel_modules_defaults" in text
    assert "kernel_modules_sysctl" in text
    assert "scheduled_shutdown_timer_name" in text


def test_every_role_has_meta_and_defaults():
    """Each local role must expose defaults/main.yml and meta/main.yml."""
    roles = sorted(path for path in ROLES_DIR.iterdir() if path.is_dir())
    assert roles, "no roles found under roles/"

    missing: list[str] = []
    for role_dir in roles:
        for required in ("defaults/main.yml", "meta/main.yml"):
            if not (role_dir / required).is_file():
                missing.append(f"{role_dir.name}/{required}")

    assert not missing, "roles missing required files:\n" + "\n".join(missing)
