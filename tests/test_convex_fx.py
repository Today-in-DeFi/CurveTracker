import math
import pytest

from convex_fx import (
    ACTIVE_REWARD_TOKENS,
    CONTROLLER,
    FEE_REGISTRY,
    FXSAVE_GAUGE,
    FXSAVE_POOL,
    FXSAVE_REGISTRY,
    GAUGE_RELATIVE_WEIGHT,
    INFLATION_PARAMS,
    POOL_INFO,
    REWARD_STATE,
    REWARD_TOKEN_LENGTH,
    TOTAL_FEES,
    TOTAL_SUPPLY,
    WORKING_SUPPLY,
    ConvexFxReader,
    ConvexFxError,
)


def _word_address(address):
    return int(address, 16)


class FakeReader(ConvexFxReader):
    block = 26_539_142
    timestamp = 1_796_174_855
    implementation = "0x359c1efd3fc7e3a9b7a043c185fd5d39dec1fc81"
    controller = "0xe60eb8098b34ed775ac44b1dde864e098c6d7f37"
    rewards = "0x0c65e9680feb9ebce5abb350c6c247324240429f"
    fee_registry = "0x4f258fecc91b2ff162ca702c2bd9abf2af089611"

    def __init__(self):
        pass

    def _rpc(self, method, params):
        if method == "eth_blockNumber":
            return hex(self.block)
        if method == "eth_getBlockByNumber":
            return {"timestamp": hex(self.timestamp)}
        raise AssertionError(method)

    def _call(self, target, data, block_hex):
        assert block_hex == hex(self.block)
        selector = data[:10]
        if target == FXSAVE_REGISTRY and selector == POOL_INFO:
            return [_word_address(self.implementation),
                    _word_address(FXSAVE_GAUGE),
                    _word_address(FXSAVE_POOL),
                    _word_address(self.rewards), 1]
        if target == FXSAVE_GAUGE:
            return {
                INFLATION_PARAMS: [2_265_410_958_904_108, 1_821_189_779],
                TOTAL_SUPPLY: [586_187_728_339_185_308_315_674],
                WORKING_SUPPLY: [366_401_470_914_485_827_679_214],
                CONTROLLER: [_word_address(self.controller)],
            }[selector]
        if target == self.controller and selector == GAUGE_RELATIVE_WEIGHT:
            return [27_554_424_649_433_518]
        if target == self.implementation and selector == FEE_REGISTRY:
            return [_word_address(self.fee_registry)]
        if target == self.fee_registry and selector == TOTAL_FEES:
            return [1700]
        raise AssertionError((target, selector))

    def _price(self, block_timestamp):
        assert block_timestamp == self.timestamp
        return {"usd": 11.642394590321752, "timestamp": self.timestamp - 276,
                "timestamp_iso": "2026-12-02T01:22:59Z",
                "age_seconds": 276, "source": "defillama_coins"}

    def _gauge_extras(self, block_hex, block_timestamp):
        return [{"token_address": "0x365accfca291e7d3914637abf1f7635db165bb09",
                 "is_fxn": True, "rate_raw": 92592592592592,
                 "finish_at": 1770868175, "active": False}]

    def _convex_extras(self, rewards_contract, block_hex, block_timestamp):
        assert rewards_contract == self.rewards
        return {"contract": rewards_contract, "reward_state": 1,
                "token_count": 0, "streams": []}


def test_exact_fx_route_publishes_net_forward_range_without_base_or_claimables(
        monkeypatch):
    monkeypatch.setattr("convex_fx.time.time", lambda: FakeReader.timestamp + 17)
    result = FakeReader().get_fxsave_rate(
        pool_tvl_usd=647_955.7016747694,
        lp_total_supply_raw=586_311_336_765_872_604_704_805,
        lp_source_timestamp_ms=FakeReader.timestamp * 1000)

    assert result["registry"] == FXSAVE_REGISTRY
    assert result["pool_id"] == 40
    assert result["gauge"] == FXSAVE_GAUGE
    assert result["base_apy_included"] is False
    assert result["fees"]["total_bps"] == 1700
    assert result["completeness"]["status"] == "complete_for_boost_range"
    assert result["completeness"]["claimable_balances_included"] is False
    assert result["extra_reward_streams"]["convex"]["token_count"] == 0

    gross = result["minted_fxn"]["gross_apr_percent_range"]
    net = result["minted_fxn"]["net_apr_percent_range"]
    assert math.isclose(gross[1] / gross[0], 2.5)
    assert math.isclose(net[0], gross[0] * 0.83)
    assert math.isclose(net[1], gross[1] * 0.83)
    assert 1.8 < net[0] < 2.0
    assert 4.6 < net[1] < 4.8


def test_json_export_exposes_convex_fx_as_separate_schema_path(
        exporter, make_pool, monkeypatch):
    monkeypatch.setattr("convex_fx.time.time", lambda: FakeReader.timestamp + 17)
    fx = FakeReader().get_fxsave_rate(
        pool_tvl_usd=647_955.7016747694,
        lp_total_supply_raw=586_311_336_765_872_604_704_805,
        lp_source_timestamp_ms=FakeReader.timestamp * 1000)
    payload = exporter._build_pools_array([
        make_pool(address=FXSAVE_POOL, convex_fx=fx)])

    latest = payload[0]["latest"]
    assert latest["convex_fx"]["rate_kind"] == "forward_apr"
    assert "convex" not in latest
    assert latest["base_apy"] == 2.5


def test_stale_lp_clock_rejected(monkeypatch):
    monkeypatch.setattr("convex_fx.time.time", lambda: FakeReader.timestamp)
    with pytest.raises(ConvexFxError, match="LP source clock"):
        FakeReader().get_fxsave_rate(1, 10**18, (FakeReader.timestamp - 3601) * 1000)


def test_unqualified_route_exports_null(exporter, make_pool):
    latest = exporter._build_pools_array([
        make_pool(address=FXSAVE_POOL, convex_fx_enabled=True)])[0]["latest"]
    assert latest["convex_fx"] is None
    assert latest["base_apy"] == 2.5
