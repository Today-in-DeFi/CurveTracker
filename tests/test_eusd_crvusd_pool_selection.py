"""The Convex wrapper must resolve to its exact underlying eUSD/crvUSD LP."""

import json
from pathlib import Path


POOL = "0x91285c4fc766fff6f3acafeec7a0423275257fae"


def test_eusd_crvusd_pool_is_selected_without_wrapper_yield_integrations():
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
            "eUSD/crvUSD (underlying Curve LP for Convex Booster pid 293; "
            "wrapper yield tracked separately)"),
        "stakedao_enabled": False,
        "beefy_enabled": False,
        "convex_enabled": False,
    }]
