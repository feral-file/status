"""CSV header + config: verdict column present, the retired schema-1
per-gateway columns absent, own gateways excluded from the public pool, YAML
pool entries normalised."""

from __future__ import annotations

import pytest

import config as config_module
import csv as _csv

from census import CensusCheckpointError, compact_csv, csv_header_v2
from config import CensusConfig, Config, PublicGateway


def test_v2_header_matches_the_plan():
    assert csv_header_v2("ipfs.feralfile.com") == [
        "chain", "contract", "token_id", "exhibition", "resource", "url",
        "hosting", "host_or_gateway", "cid",
        "ipfs_feralfile_com_ok", "public_fetch",
        "providers_total", "providers_ff", "providers_nonff", "provider_ids", "verdict",
        "http_status", "content_type", "detail",
    ]


# The pre-2026-09 shape, as found in feral-file/status data/census/ up to
# token_census_20260901T093949Z.csv. Never produced again; still refused on
# resume so an old CSV cannot be appended to.
SCHEMA_1_HEADER = [
    "chain", "contract", "token_id", "exhibition", "resource", "url",
    "hosting", "host_or_gateway", "cid",
    "ipfs_io_ok", "ipfs_feralfile_com_ok", "dweb_link_ok",
    "http_status", "content_type", "detail",
]


def test_v2_header_drops_the_schema_1_gateway_columns():
    v2 = csv_header_v2("ipfs.feralfile.com")
    assert "verdict" in v2
    assert "ipfs_io_ok" not in v2 and "dweb_link_ok" not in v2
    assert "verdict" not in SCHEMA_1_HEADER  # consumers detect v2 by the verdict column


def test_defaults_are_schema_2_with_a_measured_pool():
    c = Config().census
    assert c.schema == 2
    assert c.own_gateways[0] == "ipfs.feralfile.com"
    assert {g.operator for g in c.public_gateways} >= {"shipyard", "pinata", "4everland"}
    assert all(g.host not in c.own_gateways for g in c.public_gateways)
    assert c.rate_limit_cooldown_max_ms == 600_000
    config_module.validate(Config())


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(schema=3),
        dict(schema=1),  # retired
        dict(own_gateways=()),
        dict(own_gateways=("https://ipfs.feralfile.com",)),
        dict(routing_endpoints=()),
        dict(routing_endpoints=("http://cid.contact",)),
        dict(routing_min_interval_ms=-1),
        dict(public_gateways=()),
        dict(public_gateways=(PublicGateway("ipfs.feralfile.com", "ff"),)),  # ours in the public pool
        dict(public_gateways=(PublicGateway("ipfs.io", "a"), PublicGateway("ipfs.io", "b"))),
        dict(public_fetch_attempts=0),
        dict(public_probes_per_hour=0),
        dict(public_window_share=0.0),
        dict(release_probe_min_gap_sec=-1),
        dict(public_gateways=(PublicGateway("ipfs.io", "a", None, "not a name"),)),  # bad auth_header_env
        dict(provider_ids_max=-1),
        dict(own_peer_ids=()),
        dict(own_peer_ids=("12D3KooWtest",)),  # too short to be a peer ID
        dict(own_peer_ids=("12D3KooW0OIl" + "x" * 40,)),  # 0/O/I/l are not base58
    ],
)
def test_invalid_v2_config_rejected(kwargs):
    with pytest.raises(ValueError):
        config_module.validate(Config(census=CensusConfig(**kwargs)))


def test_schema_1_is_refused():
    with pytest.raises(ValueError, match="Schema 1"):
        config_module.validate(Config(census=CensusConfig(schema=1)))


def test_yaml_pool_entries_normalise_to_public_gateway(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_text(
        "census:\n"
        "  public_gateways:\n"
        "    - {host: IPFS.io, operator: Shipyard, probes_per_hour: 150}\n"
        "    - host: gateway.pinata.cloud\n"
        "      operator: pinata\n"
        "    - 4everland.io\n"
        "  own_peer_ids: [12D3KooWAdUhAD3u59bBRZrPAkEPLqtGt7Vcd9e2FVP4E1uEewyM]\n",
        encoding="utf-8",
    )
    cfg = config_module.load(str(p))
    assert cfg.census.public_gateways == (
        PublicGateway("ipfs.io", "shipyard", 150),
        PublicGateway("gateway.pinata.cloud", "pinata"),
        PublicGateway("4everland.io", "4everland.io"),  # operator defaults to the host
    )
    assert all(g.auth_header_env == "" for g in cfg.census.public_gateways)
    assert cfg.census.own_peer_ids == ("12D3KooWAdUhAD3u59bBRZrPAkEPLqtGt7Vcd9e2FVP4E1uEewyM",)


def test_yaml_pool_entry_of_the_wrong_shape_is_rejected(tmp_path):
    p = tmp_path / "cfg.yaml"
    p.write_text("census:\n  public_gateways:\n    - {operator: x}\n", encoding="utf-8")
    with pytest.raises(ValueError):
        config_module.load(str(p))


def test_v2_run_refuses_to_resume_a_v1_csv(tmp_path):
    """A schema-1 CSV (pre-2026-09) or a different own gateway is a config
    change mid-run: compaction must refuse rather than append mixed rows."""
    p = tmp_path / "c.csv"
    with p.open("w", encoding="utf-8", newline="") as fh:
        _csv.writer(fh).writerow(SCHEMA_1_HEADER)
    with pytest.raises(CensusCheckpointError, match="schema"):
        compact_csv(p, set(), csv_header_v2("ipfs.feralfile.com"))
    with p.open("w", encoding="utf-8", newline="") as fh:
        _csv.writer(fh).writerow(csv_header_v2("ipfs.feralfile.com"))
    with pytest.raises(CensusCheckpointError):
        compact_csv(p, set(), csv_header_v2("ipfs.bitmark.com"))


def test_retired_per_10min_keys_are_read_as_per_hour(tmp_path, caplog):
    p = tmp_path / "cfg.yaml"
    p.write_text("census:\n  public_probes_per_10min: 300\n  public_gateways:\n    - {host: ipfs.io, operator: shipyard, probes_per_10min: 150}\n", encoding="utf-8")
    cfg = config_module.load(str(p))
    assert cfg.census.public_probes_per_hour == 1800
    assert cfg.census.public_gateways[0].probes_per_hour == 900
    assert "retired" in caplog.text


@pytest.mark.parametrize("bad", [
    "    - {host: ipfs.io, probes_per_hour: 0}\n",
    "    - {host: ipfs.io, probes_per_hour: many}\n",
    "    - {host: ipfs.io, probes_per_hour: true}\n",
    "    - {host: ipfs.io, probes_per_hour: 1.5}\n",
    "    - {host: ipfs.io, probes_per_hour: '150'}\n",
    "    - {host: ipfs.io, probes_per_10min: many}\n",
])
def test_bad_per_operator_budget_is_rejected(tmp_path, bad):
    p = tmp_path / "cfg.yaml"
    p.write_text("census:\n  public_gateways:\n" + bad, encoding="utf-8")
    with pytest.raises(ValueError):
        config_module.load(str(p))
