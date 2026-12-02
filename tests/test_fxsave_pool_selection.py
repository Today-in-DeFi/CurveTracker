"""The Convex f(x) wrapper must resolve to its exact underlying Curve LP."""

import json
from pathlib import Path


POOL = "0xb6e4821c6fcabe32f5f452dfd3ef20ce2a3a48e2"


def test_fxsave_pool_is_selected_without_generic_yield_integrations():
    config = json.loads(
        (Path(__file__).parents[1] / "pools.json").read_text())
    matches = [
        entry for entry in config["pools"]
        if entry["pool"].lower() == POOL
    ]

    assert matches == [{
        "chain": "ethereum",
        "pool": POOL,
        "comment": (
            "fxSAVE/scrvUSD (underlying Curve LP for Convex f(x) pool 40; "
            "wrapper yield tracked separately)"),
        "stakedao_enabled": False,
        "beefy_enabled": False,
        "convex_enabled": False,
        "convex_fx_enabled": True,
    }]
