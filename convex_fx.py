"""Forward reward-rate reader for Convex's f(x) gauge integration.

This is deliberately separate from the ordinary Convex Curve adapter.  f(x)
gauges mint FXN through their own minter/controller and do not expose the CRV
BaseRewardPool drip ABI used by ``curve.convexfinance.com``.
"""

import math
import os
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

import requests

from ethereum_onchain import DEFAULT_RPC_URLS
from onchain_rpc import ContractCallError, RPCTransportError


SECONDS_PER_YEAR = 31_536_000
FEE_DENOMINATOR = 10_000
FXN = "0x365accfca291e7d3914637abf1f7635db165bb09"
PRICE_URL = f"https://coins.llama.fi/prices/current/ethereum:{FXN}"
MAX_PRICE_AGE_SECONDS = 3600
MAX_BLOCK_AGE_SECONDS = 900
MAX_FUTURE_SKEW_SECONDS = 300

# Exact route requested by the f(x) registry.  Keeping it explicit prevents an
# ordinary Convex pid (or Curve's unrelated CRV gauge) being substituted.
FXSAVE_POOL = "0xb6e4821c6fcabe32f5f452dfd3ef20ce2a3a48e2"
FXSAVE_REGISTRY = "0xdb95d646012bb87ac2e6cd63eab2c42323c1f5af"
FXSAVE_PID = 40
FXSAVE_GAUGE = "0x6fcfe767c479ef1f2d8c7a4b27e2abadd355910f"

# Verified selectors (Solidity signatures are documented beside each use).
INFLATION_PARAMS = "0x0181b607"       # inflationParams()
TOTAL_SUPPLY = "0x18160ddd"           # totalSupply()
WORKING_SUPPLY = "0xc8562f72"         # workingSupply()
CONTROLLER = "0xf77c4791"             # controller()
ACTIVE_REWARD_TOKENS = "0x30ae4bba"   # getActiveRewardTokens()
REWARD_DATA = "0x48e5d9f8"            # rewardData(address)
GAUGE_RELATIVE_WEIGHT = "0xd3078c94"  # gauge_relative_weight(address,uint256)
POOL_INFO = "0x1526fe27"               # poolInfo(uint256)
FEE_REGISTRY = "0xb3a408b8"            # feeRegistry()
TOTAL_FEES = "0x13114a9d"              # totalFees()
REWARD_STATE = "0x582c7928"            # rewardState()
REWARD_TOKEN_LENGTH = "0x857cb94a"     # rewardTokenLength()
REWARD_TOKENS = "0x7bb7bed1"           # rewardTokens(uint256)


class ConvexFxError(RuntimeError):
    """The exact f(x) rate could not be qualified; never substitute zero."""


def _arg_uint(value: int) -> str:
    return format(value, "064x")


def _arg_address(value: str) -> str:
    return value.lower().removeprefix("0x").rjust(64, "0")


def _address(word: int) -> str:
    return "0x" + format(word, "040x")


def _iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")


class ConvexFxReader:
    """Read a single block-consistent, protocol-only f(x) reward snapshot."""

    def __init__(self, rpc_urls: Optional[List[str]] = None,
                 timeout: int = 15, session=None):
        configured = os.getenv("ETHEREUM_RPC_URL")
        self.rpc_urls = list(rpc_urls or
                             ([configured] + list(DEFAULT_RPC_URLS)
                              if configured else DEFAULT_RPC_URLS))
        self.timeout = timeout
        self.session = session or requests.Session()

    def _rpc(self, method: str, params: List) -> str:
        transport_errors = []
        contract_errors = []
        payload = {"jsonrpc": "2.0", "method": method,
                   "params": params, "id": 1}
        for url in self.rpc_urls:
            try:
                response = self.session.post(
                    url, json=payload, timeout=self.timeout)
                response.raise_for_status()
                body = response.json()
            except Exception as exc:
                transport_errors.append(f"{url}: {exc}")
                continue
            if "error" in body:
                contract_errors.append(f"{url}: {body['error']}")
                continue
            result = body.get("result")
            if result is None or result == "0x":
                contract_errors.append(f"{url}: empty result")
                continue
            return result
        errors = contract_errors + transport_errors
        error = ContractCallError if contract_errors else RPCTransportError
        raise error(f"Convex f(x) {method} failed: {'; '.join(errors)}")

    def _call(self, target: str, data: str, block_hex: str) -> List[int]:
        raw = self._rpc("eth_call", [
            {"to": target, "data": data}, block_hex])
        body = raw.removeprefix("0x")
        return [int(body[i:i + 64], 16)
                for i in range(0, len(body) - 63, 64)]

    def _price(self, block_timestamp: int) -> Dict:
        try:
            response = self.session.get(PRICE_URL, timeout=self.timeout)
            response.raise_for_status()
            mark = response.json()["coins"][f"ethereum:{FXN}"]
            price = float(mark["price"])
            timestamp = int(mark["timestamp"])
        except Exception as exc:
            raise ConvexFxError(f"FXN price unavailable: {exc}") from exc
        age = block_timestamp - timestamp
        if not math.isfinite(price) or price <= 0:
            raise ConvexFxError(f"FXN price is not positive ({price})")
        if age > MAX_PRICE_AGE_SECONDS or age < -MAX_FUTURE_SKEW_SECONDS:
            raise ConvexFxError(
                f"FXN price clock is invalid: age={age}s at block clock")
        return {"usd": price, "timestamp": timestamp,
                "timestamp_iso": _iso(timestamp), "age_seconds": age,
                "source": "defillama_coins"}

    def get_fxsave_rate(self, pool_tvl_usd: float,
                        lp_total_supply_raw: int,
                        lp_source_timestamp_ms: int) -> Dict:
        """Return the exact-route forward FXN APR basis and boost range.

        A user-specific point APR is intentionally absent: f(x) assigns each
        staking vault its own working-balance ratio.  The public protocol row
        can qualify the 40%-100% range; a consumer may select a point only
        after supplying that vault's workingBalanceOf / balanceOf ratio.
        """
        block = int(self._rpc("eth_blockNumber", []), 16)
        block_hex = hex(block)
        block_data = self._rpc("eth_getBlockByNumber", [block_hex, False])
        # Some test transports return a decoded dict directly.
        if not isinstance(block_data, dict):
            raise ConvexFxError("block response was not an object")
        block_timestamp = int(block_data["timestamp"], 16)
        observed_at = int(time.time())
        block_age = observed_at - block_timestamp
        if (block_age > MAX_BLOCK_AGE_SECONDS or
                block_age < -MAX_FUTURE_SKEW_SECONDS):
            raise ConvexFxError(
                f"Ethereum block clock is invalid: age={block_age}s")
        if type(lp_source_timestamp_ms) is not int:
            raise ConvexFxError("Curve LP source timestamp is missing or invalid")
        lp_age = block_timestamp - lp_source_timestamp_ms / 1000
        if not -MAX_FUTURE_SKEW_SECONDS <= lp_age <= MAX_PRICE_AGE_SECONDS:
            raise ConvexFxError(f"Curve LP source clock is invalid: age={lp_age}s")

        pool_info = self._call(
            FXSAVE_REGISTRY, POOL_INFO + _arg_uint(FXSAVE_PID), block_hex)
        if len(pool_info) < 5:
            raise ConvexFxError("poolInfo(40) returned an incomplete tuple")
        implementation, gauge, staking_token, rewards_contract = (
            _address(pool_info[0]), _address(pool_info[1]),
            _address(pool_info[2]), _address(pool_info[3]))
        if gauge.lower() != FXSAVE_GAUGE or staking_token.lower() != FXSAVE_POOL:
            raise ConvexFxError(
                "registry pid 40 no longer maps to the configured gauge/LP")
        if pool_info[4] != 1:
            raise ConvexFxError("registry pid 40 is not active")

        inflation = self._call(FXSAVE_GAUGE, INFLATION_PARAMS, block_hex)
        total_supply = self._call(FXSAVE_GAUGE, TOTAL_SUPPLY, block_hex)[0]
        working_supply = self._call(
            FXSAVE_GAUGE, WORKING_SUPPLY, block_hex)[0]
        controller = _address(self._call(
            FXSAVE_GAUGE, CONTROLLER, block_hex)[0])
        weight = self._call(
            controller,
            GAUGE_RELATIVE_WEIGHT + _arg_address(FXSAVE_GAUGE) +
            _arg_uint(block_timestamp), block_hex)[0]
        fee_registry = _address(self._call(
            implementation, FEE_REGISTRY, block_hex)[0])
        fee_bps = self._call(fee_registry, TOTAL_FEES, block_hex)[0]

        if not (inflation and total_supply > 0 and working_supply > 0):
            raise ConvexFxError("gauge supply or inflation inputs are zero")
        if not (0 <= fee_bps < FEE_DENOMINATOR):
            raise ConvexFxError(f"invalid fee total {fee_bps} bps")
        if not math.isfinite(pool_tvl_usd) or pool_tvl_usd <= 0 or lp_total_supply_raw <= 0:
            raise ConvexFxError("LP valuation inputs are missing")

        price = self._price(block_timestamp)
        lp_price = pool_tvl_usd / (lp_total_supply_raw / 1e18)
        emission_per_second = inflation[0] * weight / 1e36
        annual_reward_usd = (emission_per_second * SECONDS_PER_YEAR *
                             price["usd"])
        working_value_usd = working_supply / 1e18 * lp_price
        gross_min = annual_reward_usd * 0.4 / working_value_usd * 100
        gross_max = annual_reward_usd / working_value_usd * 100
        fee_factor = 1 - fee_bps / FEE_DENOMINATOR
        net_min, net_max = gross_min * fee_factor, gross_max * fee_factor
        aggregate_gross = annual_reward_usd / (
            total_supply / 1e18 * lp_price) * 100
        aggregate_net = aggregate_gross * fee_factor

        gauge_extras = self._gauge_extras(block_hex, block_timestamp)
        convex_extras = self._convex_extras(
            rewards_contract, block_hex, block_timestamp)

        return {
            "protocol": "convex_fx",
            "chain": "ethereum",
            "registry": FXSAVE_REGISTRY,
            "pool_id": FXSAVE_PID,
            "gauge": FXSAVE_GAUGE,
            "staking_token": FXSAVE_POOL,
            "rate_kind": "forward_apr",
            "base_apy_included": False,
            "reward_token": "FXN",
            "reward_token_address": FXN,
            "minted_fxn": {
                "gross_apr_percent_range": [gross_min, gross_max],
                "net_apr_percent_range": [net_min, net_max],
                "aggregate_gross_apr_percent": aggregate_gross,
                "aggregate_net_apr_percent": aggregate_net,
                "emission_tokens_per_second": emission_per_second,
                "emission_tokens_per_year": (
                    emission_per_second * SECONDS_PER_YEAR),
                "working_balance_ratio_range": [0.4, 1.0],
            },
            "fees": {"total_bps": fee_bps,
                     "total_percent": fee_bps / 100,
                     "source": "feeRegistry.totalFees"},
            "valuation": {
                "pool_tvl_usd": pool_tvl_usd,
                "lp_total_supply": lp_total_supply_raw / 1e18,
                "lp_price_usd": lp_price,
                "lp_source": "curve_getPools_ethereum_factory-stable-ng",
                "lp_source_timestamp_ms": lp_source_timestamp_ms,
                "lp_source_age_seconds": lp_age,
                "fxn_price": price,
            },
            "gauge_state": {
                "inflation_rate_raw": inflation[0],
                "future_epoch_time": inflation[1],
                "relative_weight_raw": weight,
                "total_supply_raw": total_supply,
                "working_supply_raw": working_supply,
            },
            "extra_reward_streams": {
                "gauge": gauge_extras,
                "convex": convex_extras,
            },
            "clocks": {
                "ethereum_block": block,
                "ethereum_block_timestamp": block_timestamp,
                "ethereum_block_timestamp_iso": _iso(block_timestamp),
                "valuation_observed_at": observed_at,
                "ethereum_block_age_seconds": block_age,
            },
            "completeness": {
                "status": "complete_for_boost_range",
                "total_reward_apr_is_point_value": False,
                "total_reward_apr_percent": None,
                "active_extra_streams_excluded": any(
                    stream["active"] for stream in gauge_extras + convex_extras["streams"]),
                "minted_and_extra_fxn_separated": True,
                "claimable_balances_included": False,
                "limitation": (
                    "A point APR requires the staking vault's public "
                    "workingBalanceOf(vault)/balanceOf(vault) ratio; the "
                    "protocol-only producer publishes the qualified range."),
            },
        }

    def _dynamic_addresses(self, words: List[int]) -> List[str]:
        if len(words) < 2:
            raise ConvexFxError("dynamic address array response is incomplete")
        length = words[1]
        if len(words) < 2 + length:
            raise ConvexFxError("dynamic address array response is truncated")
        return [_address(word) for word in words[2:2 + length]]

    def _gauge_extras(self, block_hex: str,
                      block_timestamp: int) -> List[Dict]:
        tokens = self._dynamic_addresses(self._call(
            FXSAVE_GAUGE, ACTIVE_REWARD_TOKENS, block_hex))
        result = []
        for token in tokens:
            data = self._call(
                FXSAVE_GAUGE, REWARD_DATA + _arg_address(token), block_hex)
            if len(data) < 4:
                raise ConvexFxError("gauge rewardData returned an incomplete tuple")
            result.append({
                "token_address": token,
                "is_fxn": token.lower() == FXN,
                "queued_raw": data[0],
                "rate_raw": data[1],
                "last_update": data[2],
                "finish_at": data[3],
                "active": data[1] > 0 and data[3] > block_timestamp,
            })
        return result

    def _convex_extras(self, rewards_contract: str, block_hex: str,
                       block_timestamp: int) -> Dict:
        state = self._call(rewards_contract, REWARD_STATE, block_hex)[0]
        count = self._call(
            rewards_contract, REWARD_TOKEN_LENGTH, block_hex)[0]
        streams = []
        for index in range(count):
            token = _address(self._call(
                rewards_contract,
                REWARD_TOKENS + _arg_uint(index), block_hex)[0])
            data = self._call(
                rewards_contract, REWARD_DATA + _arg_address(token), block_hex)
            if len(data) < 4:
                raise ConvexFxError("Convex rewardData returned an incomplete tuple")
            streams.append({
                "token_address": token,
                "period_finish": data[0],
                "rate_raw": data[1],
                "last_update": data[2],
                "active": data[1] > 0 and data[0] > block_timestamp,
            })
        return {"contract": rewards_contract, "reward_state": state,
                "token_count": count, "streams": streams}
