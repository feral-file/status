"""Test fixtures."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


@pytest.fixture
def make_cfg(tmp_path):
    """Build a Config object pointing at a tmp state directory."""
    from config import (
        Config,
        CacheConfig,
    )

    def _builder(**overrides):
        state_dir = tmp_path / "state"
        state_dir.mkdir(exist_ok=True)
        defaults = dict(
            cache=CacheConfig(
                path=str(state_dir / "token-cache.json"),
                refresh_on_updatedAt_change=True,
            ),
        )
        defaults.update(overrides)
        cfg = Config(**defaults)
        # The census pool persists gateway usage; a test must never read or
        # write the real state file (a stale learned cap there once made
        # every scanner test wait out a "spent" hour for real).
        from config import CensusConfig
        import dataclasses
        if cfg.census.gateway_usage_path == CensusConfig().gateway_usage_path:
            cfg = dataclasses.replace(
                cfg, census=dataclasses.replace(cfg.census, gateway_usage_path=str(state_dir / "census_gateway_usage.json"))
            )
        return cfg

    return _builder


@pytest.fixture
def state_dir(tmp_path):
    p = tmp_path / "state"
    p.mkdir(exist_ok=True)
    return p


@pytest.fixture
def mock_session():
    """A bare requests.Session; tests mock URLs via the ``responses`` library."""
    import requests

    return requests.Session()
