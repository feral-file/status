"""CensusConfig validation rules."""

from __future__ import annotations

import dataclasses

import pytest

import config as config_module
from config import CensusConfig, Config, gateway_slug


def _cfg(**census_kwargs):
    return Config(census=CensusConfig(**census_kwargs))


def test_defaults_validate():
    config_module.validate(_cfg())


def test_gateway_slug():
    assert gateway_slug("ipfs.feralfile.com") == "ipfs_feralfile_com"
    assert gateway_slug("DWeb.Link") == "dweb_link"
    assert gateway_slug("some-gw.example.com") == "some_gw_example_com"


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(workers=0),
        dict(per_host_min_interval_ms=-1),
        dict(probe_follow_redirects=0),
        dict(schema=1),  # retired 2026-09 (plan-tiered-gateway-pool.md section 12.1)
        dict(checkpoint_every_tokens=0),
        dict(probe_retry_delay_ms=-1),
    ],
)
def test_invalid_census_config_rejected(kwargs):
    with pytest.raises(ValueError):
        config_module.validate(_cfg(**kwargs))


def test_yaml_census_block_merges(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_text(
        "census:\n"
        "  own_gateways:\n"
        "    - ipfs.feralfile.com\n"
        "    - ipfs.bitmark.com\n"
        "  per_host_min_interval_ms: 500\n"
        # A retired schema-1 key left in a deployed config must not break the
        # loader (plan section 12.6: unknown keys are ignored on purpose).
        "  ipfs_probe_gateways:\n"
        "    - ipfs.io\n",
        encoding="utf-8",
    )
    cfg = config_module.load(str(p))
    assert cfg.census.own_gateways == ("ipfs.feralfile.com", "ipfs.bitmark.com")
    assert cfg.census.per_host_min_interval_ms == 500
    assert cfg.census.workers == 4  # untouched default
