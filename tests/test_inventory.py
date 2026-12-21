from pathlib import Path

import pytest

from auto_patchinator.actions.types import Identity
from auto_patchinator.config.inventory import InventoryError, load_inventory
from auto_patchinator.errors import UserFacingError

YAML = """
stretched_sh_sites: [milano, roma]
pas_port: 10100
pas_gateway: pas.sky.local
pas_splunk_suffix: pas.prd.spk
pas_root_suffix: pas.prd.spk.root

hosts:
  prdhost01:
    role: deployer
    site: milano
  prdhost02:
    role: indexer
    site: roma
    pas_domain_suffix: .sky.local
    manual_identities: [splunk]
  prdhost03:
    role: forwarder
    site: milano
    splunk_su_command: "sudo su - splunk"
"""


@pytest.fixture
def hosts_yaml(tmp_path: Path) -> Path:
    path = tmp_path / "hosts.yaml"
    path.write_text(YAML)
    return path


def test_loads_every_host(hosts_yaml: Path):
    inv = load_inventory(hosts_yaml)
    assert set(inv.hosts) == {"prdhost01", "prdhost02", "prdhost03"}
    assert inv.get("prdhost03").splunk_su_command == "sudo su - splunk"


def test_pas_suffixes_from_top_level(hosts_yaml: Path):
    inv = load_inventory(hosts_yaml)
    assert inv.pas_suffixes == {Identity.SPLUNK: "pas.prd.spk", Identity.ROOT: "pas.prd.spk.root"}


def test_pas_suffixes_default_to_prod_when_absent(tmp_path: Path):
    path = tmp_path / "hosts.yaml"
    path.write_text("hosts:\n  h1:\n    role: deployer\n    site: milano\n")
    assert load_inventory(path).pas_suffixes[Identity.SPLUNK] == "pas.prd.spk"


def test_global_settings_and_overrides(hosts_yaml: Path):
    inv = load_inventory(hosts_yaml)
    assert inv.pas_gateway == "pas.sky.local"
    assert inv.pas_gateway_address() == ("pas.sky.local", 22)
    assert inv.pas_port == 10100
    host2 = inv.get("prdhost02")
    assert host2.effective_pas_domain_suffix(inv.pas_domain_suffix) == ".sky.local"
    assert host2.is_manual_only(Identity.SPLUNK)
    assert not host2.is_manual_only(Identity.ROOT)


def test_unknown_host_raises_actionable_error(hosts_yaml: Path):
    inv = load_inventory(hosts_yaml)
    with pytest.raises(KeyError, match="not found in inventory"):
        inv.get("nosuchhost")


def test_other_site(hosts_yaml: Path):
    inv = load_inventory(hosts_yaml)
    assert inv.other_site("milano") == "roma"
    assert inv.other_site("roma") == "milano"
    with pytest.raises(ValueError):
        inv.other_site("paris")


def test_old_environments_block_is_refused(tmp_path: Path):
    """A pre-0.2 inventory (prod + test in one file) must not load silently: the test
    hosts would end up in every production host list."""
    path = tmp_path / "hosts.yaml"
    path.write_text(YAML.replace("hosts:\n", "environments:\n  prod:\n    pas_splunk_suffix: pas.prd.spk\nhosts:\n"))
    with pytest.raises(InventoryError, match="environments"):
        load_inventory(path)


def test_host_with_environment_key_is_refused(tmp_path: Path):
    path = tmp_path / "hosts.yaml"
    path.write_text(YAML + "  tsthost01:\n    role: forwarder\n    site: milano\n    environment: test\n")
    with pytest.raises(UserFacingError, match="tsthost01"):
        load_inventory(path)


def test_the_real_inventory_loads():
    inv = load_inventory(Path(__file__).resolve().parent.parent / "inventory" / "hosts.yaml")
    assert inv.hosts
    assert not any(h.startswith("tst") for h in inv.hosts)
