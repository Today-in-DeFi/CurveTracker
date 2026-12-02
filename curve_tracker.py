#!/usr/bin/env python3
"""
Curve Finance Pool Tracker
Fetches TVL, APY, and rewards data for Curve pools
"""

import requests
import json
import time
from typing import Dict, List, Optional, Union
from dataclasses import dataclass, field
from tabulate import tabulate
import argparse
import sys
import os
from datetime import datetime
from dotenv import load_dotenv

# Plasma on-chain data fetcher
try:
    from plasma_onchain import get_fetcher as get_plasma_fetcher
    PLASMA_ONCHAIN_AVAILABLE = True
except ImportError:
    PLASMA_ONCHAIN_AVAILABLE = False

# Monad on-chain data fetcher
try:
    from monad_onchain import get_fetcher as get_monad_fetcher
    MONAD_ONCHAIN_AVAILABLE = True
except ImportError:
    MONAD_ONCHAIN_AVAILABLE = False

# Google Sheets imports (optional)
try:
    import gspread
    from google.auth import default
    from google.oauth2 import service_account
    from gspread_dataframe import set_with_dataframe
    import pandas as pd
    SHEETS_AVAILABLE = True
except ImportError:
    SHEETS_AVAILABLE = False

# Load environment variables
load_dotenv()


@dataclass
class PoolData:
    name: str
    chain: str
    address: str
    tvl: float
    base_apy: float
    crv_rewards_apy: float
    other_rewards: List[Dict[str, Union[str, float]]]
    coins: List[str]
    coin_ratios: List[str]
    eth_amounts: List[str]  # ETH amounts for ETH pools
    # Next-period CRV projection, kept separate from the current rate in
    # crv_rewards_apy. These diverge whenever gauge weight shifts, and
    # conflating them overstated every published CRV APR. See _select_crv_apy.
    crv_rewards_future_apy: Optional[Union[float, List[float]]] = None
    coin_amounts: List[float] = field(default_factory=list)  # Individual coin amounts
    coin_prices: List[float] = field(default_factory=list)   # Individual coin prices
    coin_addresses: List[Optional[str]] = field(default_factory=list)
    # StakeDAO fields
    stakedao_apy: Optional[float] = None
    stakedao_tvl: Optional[float] = None
    stakedao_boost: Optional[float] = None
    # USD capacity remaining before StakeDAO's gauge boost starts to decay.
    # Negative means the locker is already past full-boost capacity.
    stakedao_boost_headroom_usd: Optional[float] = None
    # Platform fee as a percentage (e.g. 16.5), derived not reported.
    stakedao_fees: Optional[float] = None
    # Beefy fields
    beefy_apy: Optional[float] = None
    beefy_boost: Optional[float] = None
    beefy_tvl: Optional[float] = None
    beefy_vault_id: Optional[str] = None
    # Convex fields
    convex_apy: Optional[float] = None
    convex_tvl: Optional[float] = None
    convex_pool_id: Optional[int] = None
    convex_boost: Optional[float] = None
    convex_boost_headroom_usd: Optional[float] = None
    # Exact Convex f(x) forward FXN rate. Kept separate from ordinary Convex
    # because f(x) does not use the Curve BaseRewardPool CRV/CVX drip ABI.
    convex_fx: Optional[Dict] = None
    convex_fx_enabled: bool = False


# Network defaults shared by every upstream JSON API. Without a timeout a
# hung upstream stalls the whole cron run; without retries a single blip
# silently drops that protocol's data for the run.
REQUEST_TIMEOUT = 15
REQUEST_ATTEMPTS = 3
RETRY_BACKOFF_SECONDS = 2

# Exit code for "completed, but some data is missing or was rejected".
# Kept distinct from 1 so monitoring can tell a partial outage from a crash.
EXIT_DATA_QUALITY = 2

# A replace that drops a tab below this fraction of its previous row count is
# treated as a mistake rather than a real shrink. Tuned to allow ordinary
# churn (removing a pool or two) while catching truncation.
SHRINK_GUARD_RATIO = 0.5


def _normalise_apy_range(raw) -> Optional[List[float]]:
    """Coerce a Curve APY field into a [min, max] pair, or None if unusable."""
    if not raw:
        return None
    if len(raw) >= 2:
        return [raw[0], raw[1]]
    return [raw[0], raw[0]]


def select_crv_apy(gauge_data: Dict) -> tuple:
    """Pick the current CRV APR, and separately the next-period projection.

    Curve exposes gaugeCrvApy (what the gauge pays now) and gaugeFutureCrvApy
    (what it will pay after the current gauge vote takes effect). This code
    used to prefer the *future* value on a guess that it "might be more
    accurate", and published it in a field labelled current CRV rewards.

    The two diverge whenever gauge weight shifts -- on BOLD/USDC as of
    2026-07-21, 0.12-0.29% current versus 0.45-1.13% future, a 3.9x
    overstatement. Every consumer ranking pools on CRV APR inherited it.

    Returns (current, future); either may be None when the gauge omits it.
    Falls back to the future value only when there is no current one, since a
    projection is better than nothing -- but never silently replaces a
    current value that exists.
    """
    current = _normalise_apy_range(gauge_data.get('gaugeCrvApy'))
    future = _normalise_apy_range(gauge_data.get('gaugeFutureCrvApy'))
    return (current if current is not None else future), future


def parse_gauge_rewards(pool: Dict) -> List[Dict]:
    """Extract extra gauge incentive streams from a Curve getPools entry.

    Curve returns these under `gaugeRewards`, which this tracker previously
    never read -- extra rewards were sourced from StakeDAO instead, so any
    incentivised pool without StakeDAO coverage silently reported none.

    Expired streams are kept with `active: False` rather than dropped, so a
    consumer can tell "incentive ended" from "never had one". Note that
    `active` is derived from apy > 0, NOT from the gauge's period_finish,
    which no Curve endpoint exposes -- a stream that has lapsed and one
    whose rate is momentarily zero are indistinguishable here. Carrying a
    real period_finish needs an on-chain reward_data() read.
    """
    rewards = []
    for entry in pool.get('gaugeRewards') or []:
        if not isinstance(entry, dict):
            continue
        symbol = entry.get('symbol')
        if not symbol:
            continue
        try:
            apy = float(entry.get('apy') or 0)
        except (TypeError, ValueError):
            continue

        rewards.append({
            'token': symbol,
            'apy': apy,
            'active': apy > 0,
            'token_address': entry.get('tokenAddress'),
            'gauge_address': entry.get('gaugeAddress'),
            'source': 'curve_gauge',
        })
    return rewards


def is_suspicious_shrink(existing_rows: int, new_rows: int,
                         ratio: float = SHRINK_GUARD_RATIO) -> bool:
    """Would replacing `existing_rows` with `new_rows` lose a suspicious amount?

    Replacing a sheet tab clears it first, so a run that produced a partial
    result set silently destroys the rest. That has happened via a targeted
    --pool run, and could equally happen from a truncated pools.json or an
    upstream outage. This is the backstop that does not depend on knowing
    which of those caused it.

    Growth and small shrinks pass. An empty or unreadable existing tab passes,
    since there is nothing to lose.
    """
    if existing_rows <= 0 or new_rows >= existing_rows:
        return False
    return new_rows < existing_rows * ratio


class JSONAPIClient:
    """Shared HTTP behaviour for the upstream JSON APIs.

    Callers still get {} on failure, but the failure is also recorded on
    `failed_endpoints`. That distinction matters: an empty {} used to be
    indistinguishable from a genuine zero downstream, so an outage wrote a
    snapshot of zeros into the append-only history as if it were observed.
    """

    BASE_URL = ""
    LABEL = "API"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            'User-Agent': 'CurveTracker/1.0'
        })
        self.failed_endpoints = []

    def _make_request(self, endpoint: str) -> Union[Dict, List]:
        """Make API request with retries, returning {} once attempts are exhausted."""
        # Endpoints are relative to BASE_URL, but absolute URLs are accepted
        # for the APIs that live on a different host per call.
        url = endpoint if endpoint.startswith("http") else f"{self.BASE_URL}/{endpoint}"
        last_error = None

        for attempt in range(REQUEST_ATTEMPTS):
            try:
                response = self.session.get(url, timeout=REQUEST_TIMEOUT)
                response.raise_for_status()
                # A 200 carrying HTML (gateway error pages) raises ValueError
                # here rather than escaping as an uncaught exception.
                return response.json()
            except (requests.exceptions.RequestException, ValueError) as e:
                last_error = e
                if attempt < REQUEST_ATTEMPTS - 1:
                    delay = RETRY_BACKOFF_SECONDS * (2 ** attempt)
                    print(f"⚠️  {self.LABEL} request failed ({e}); retrying in {delay}s...")
                    time.sleep(delay)

        print(f"❌ {self.LABEL} request failed after {REQUEST_ATTEMPTS} attempts: {last_error}")
        self.failed_endpoints.append(endpoint)
        return {}

    @property
    def degraded(self) -> bool:
        """True if any request failed outright during this run."""
        return bool(self.failed_endpoints)


class CurveAPI(JSONAPIClient):
    BASE_URL = "https://api.curve.finance/v1"
    LABEL = "Curve API"

    def get_all_pools(self, chain: str) -> Dict:
        """Get all pools for a specific chain"""
        return self._make_request(f"getPools/all/{chain}")

    def get_base_apys(self, chain: str) -> Dict:
        """Get base APY data for a chain"""
        return self._make_request(f"getBaseApys/{chain}")

    def get_all_gauges(self) -> Dict:
        """Get all gauge information"""
        return self._make_request("getAllGauges")

    def get_volumes(self, chain: str) -> Dict:
        """Get volume and TVL data"""
        return self._make_request(f"getVolumes/{chain}")


class StakeDAOAPI(JSONAPIClient):
    BASE_URL = "https://api.stakedao.org"
    LABEL = "StakeDAO API"

    def get_curve_strategies(self, chain_id: str = "1") -> Dict:
        """Get Curve strategies for a specific chain"""
        return self._make_request(f"api/strategies/v2/curve/{chain_id}.json")

    def find_strategy_by_address(self, pool_address: str, chain_id: str = "1") -> Optional[Dict]:
        """Find StakeDAO strategy by Curve pool address"""
        strategies_data = self.get_curve_strategies(chain_id)

        # v2 API returns an array directly, not a dict with 'deployed' key
        if not strategies_data or not isinstance(strategies_data, list):
            return None

        pool_address_lower = pool_address.lower()

        # Search through strategies for matching pool address
        for strategy in strategies_data:
            if isinstance(strategy, dict):
                # Check if strategy has pool address or LP token address
                # Try different possible field names for the token address
                strategy_address = ''
                if 'lpToken' in strategy and isinstance(strategy['lpToken'], str):
                    strategy_address = strategy['lpToken'].lower()
                elif 'lpToken' in strategy and isinstance(strategy['lpToken'], dict):
                    strategy_address = strategy['lpToken'].get('address', '').lower()

                if strategy_address == pool_address_lower:
                    return strategy
        return None


class BeefyAPI(JSONAPIClient):
    BASE_URL = "https://api.beefy.finance"
    LABEL = "Beefy API"

    # Chain name to chain ID mapping
    CHAIN_ID_MAP = {
        'ethereum': 1,
        'polygon': 137,
        'arbitrum': 42161,
        'optimism': 10,
        'bsc': 56,
        'fantom': 250,
        'avalanche': 43114,
        'fraxtal': 252,
        'monad': 143,
    }

    def get_vaults(self) -> List[Dict]:
        """Get all Beefy vaults"""
        return self._make_request("vaults")

    def get_apy_data(self) -> Dict:
        """Get APY data for all vaults"""
        return self._make_request("apy")

    def get_tvl_data(self) -> Dict:
        """Get TVL data organized by chain and vault"""
        return self._make_request("tvl")

    def get_boosts_data(self) -> List[Dict]:
        """Get boost/incentive data"""
        return self._make_request("boosts")

    def find_curve_vault_by_address(self, pool_address: str, chain: str = "ethereum") -> Optional[Dict]:
        """Find Beefy vault by Curve pool address"""
        vaults = self.get_vaults()
        if not vaults:
            return None

        chain_id = self.CHAIN_ID_MAP.get(chain.lower(), 1)
        pool_address_lower = pool_address.lower()

        # Look for Curve vaults on the specified chain
        curve_vaults = []
        for vault in vaults:
            if (vault.get('chain') == chain and
                vault.get('tokenProviderId') == 'curve'):

                # Check if vault has the pool address (in tokenAddress or other fields)
                token_address = vault.get('tokenAddress', '').lower()
                if token_address == pool_address_lower:
                    curve_vaults.append(vault)

        # If we found exact matches, return the one with highest TVL
        if curve_vaults:
            tvl_data = self.get_tvl_data()
            chain_tvls = tvl_data.get(str(chain_id), {})

            # Add TVL to each vault and sort by TVL
            for vault in curve_vaults:
                vault_id = vault.get('id')
                vault['_tvl'] = chain_tvls.get(vault_id, 0)

            # Return vault with highest TVL
            return max(curve_vaults, key=lambda v: v.get('_tvl', 0))

        return None


class ConvexAPI(JSONAPIClient):
    LABEL = "Convex API"
    POOLS_URL = "https://curve.convexfinance.com/api/curve/pools"
    APYS_URL = "https://curve.convexfinance.com/api/curve-apys"

    def __init__(self):
        super().__init__()
        self._pools_cache = None
        self._apys_cache = None

    def _fetch_pools(self) -> List[Dict]:
        """Fetch all pool data from Convex API"""
        if self._pools_cache is not None:
            return self._pools_cache
        data = self._make_request(self.POOLS_URL)
        self._pools_cache = data.get('pools', data) if isinstance(data, dict) else data
        return self._pools_cache

    def _fetch_apys(self) -> Dict:
        """Fetch APY data from Convex API"""
        if self._apys_cache is not None:
            return self._apys_cache
        data = self._make_request(self.APYS_URL)
        self._apys_cache = data.get('apys', data) if isinstance(data, dict) else data
        return self._apys_cache

    def find_pool_by_address(self, pool_address: str) -> Optional[Dict]:
        """Find Convex pool data by Curve LP token / pool address"""
        pools = self._fetch_pools()
        pool_address_lower = pool_address.lower()
        for p in pools:
            if (p.get('address', '').lower() == pool_address_lower or
                    p.get('lpTokenAddress', '').lower() == pool_address_lower):
                return p
        return None

    def get_convex_data(self, pool_address: str) -> Dict:
        """Get Convex APY and TVL for a Curve pool address.

        Returns dict with keys: apy, tvl, pool_id, pool_key
        """
        pool = self.find_pool_by_address(pool_address)
        if not pool:
            return {}

        convex_pool_data = pool.get('convexPoolData')
        if not convex_pool_data:
            return {}

        pool_key = pool.get('id', '')
        convex_pool_id = convex_pool_data.get('id')
        convex_tvl = convex_pool_data.get('usdTotal')

        # Get APY from the apys endpoint
        apys = self._fetch_apys()
        apy_entry = apys.get(pool_key, {})

        convex_apy = None
        if apy_entry:
            base = apy_entry.get('baseApy', 0) or 0
            crv = apy_entry.get('crvApy', 0) or 0
            cvx = apy_entry.get('cvxApy', 0) or 0
            # Convex takes 17% platform fee on CRV rewards only
            crv_after_fee = crv * (1 - 0.17)
            convex_apy = base + crv_after_fee + cvx

        return {
            'apy': convex_apy,
            'tvl': convex_tvl,
            'pool_id': convex_pool_id,
            'pool_key': pool_key,
        }


class CurveTracker:
    STAKEDAO_LOCKER = '0x52f541764E6e90eeBc5c21Ff570De0e2D63766B6'
    CONVEX_VOTER = '0x989AEb4d175e16225E39E87d0D97A3360524AD80'

    def __init__(self, enable_stakedao: bool = False, enable_beefy: bool = False,
                 enable_convex: bool = False, enable_gauge_rpc: bool = True):
        self.api = CurveAPI()
        # On-chain reward expiry. Default-on: absence of period_finish should
        # mean "no such stream", not "nobody enabled the lookup".
        self.enable_gauge_rpc = enable_gauge_rpc
        self._gauge_rpc_degraded = False
        self._reward_data_cache = {}
        # Chain RPCs that failed a read this run (Plasma/Monad).
        self._onchain_degraded = set()
        # Set when a declared PegTracker price could not be resolved.
        self._pegtracker_degraded = False
        self._convex_fx_degraded = False
        self.stakedao_api = StakeDAOAPI() if enable_stakedao else None
        self.beefy_api = BeefyAPI() if enable_beefy else None
        self.convex_api = ConvexAPI() if enable_convex else None
        self._pools_cache = {}
        self._gauges_cache = {}
        self._apys_cache = {}
        self._volumes_cache = {}
        self._stakedao_cache = {}
        self._beefy_cache = {}
        self._convex_cache = {}
        self._convex_fx_cache = {}
        from convex_fx import ConvexFxReader
        self.convex_fx_reader = ConvexFxReader()

    def _enrich_rewards_with_expiry(self, chain: str, rewards: List[Dict]) -> List[Dict]:
        """Attach on-chain period_finish/rate to each gauge reward stream.

        Curve's API gives the APY but not the expiry, so a stream ending
        tomorrow looks identical to one funded for a year. Reading
        reward_data() on the gauge closes that gap, and lets `active` reflect
        the actual expiry rather than the apy > 0 proxy.

        A failed read leaves the fields absent and marks the run degraded. It
        never writes a placeholder: a zeroed period_finish would read as
        "expired in 1970" and a zeroed rate as "stream is dead".
        """
        if not self.enable_gauge_rpc or not rewards:
            return rewards

        # Gauges on other chains live behind their own RPCs; only Ethereum is
        # wired up, and guessing would produce wrong data rather than none.
        if chain.lower() != 'ethereum':
            return rewards

        from ethereum_onchain import RPCError, RPCTransportError, get_rpc

        rpc = get_rpc()
        for reward in rewards:
            gauge = reward.get('gauge_address')
            token = reward.get('token_address')
            if not gauge or not token:
                continue

            key = (gauge.lower(), token.lower())
            if key not in self._reward_data_cache:
                try:
                    self._reward_data_cache[key] = rpc.get_reward_data(gauge, token)
                except RPCTransportError as e:
                    print(f"⚠️  Gauge reward read failed for {reward['token']}: {e}")
                    self._gauge_rpc_degraded = True
                    self._reward_data_cache[key] = None
                except RPCError as e:
                    # The endpoint answered: this is a gauge/ABI/config issue,
                    # not evidence that Ethereum RPC is unavailable.
                    print(f"⚠️  Gauge reward contract read failed for {reward['token']}: {e}")
                    self._reward_data_cache[key] = None

            data = self._reward_data_cache[key]
            if not data:
                continue

            reward['period_finish'] = data['period_finish']
            reward['period_finish_iso'] = data['period_finish_iso']
            reward['distributor'] = data['distributor']
            # On-chain expiry supersedes the apy > 0 proxy.
            reward['active'] = data['active']
            reward['active_source'] = 'period_finish'
            # An expired stream's rate is whatever it was when last funded;
            # publishing it as a live rate would overstate a dead stream.
            if data['active']:
                reward['rate_per_year'] = data['rate_per_year']

        return rewards

    def _apply_pegtracker_prices(self, chain: str, pool: Dict) -> bool:
        """Set each coin's usdPrice from PegTracker where a peg_key is declared.

        Coins without a peg_key are plain $1 references (USDT, USDC) and keep
        usdPrice 1.0. Coins with a peg_key (sUSDe, USDe, AUSD, USDT0) are
        repriced from PegTracker, since the chain read gives amounts only.

        Returns True if every declared price resolved. On any failure it marks
        the run degraded and returns False, so the caller refuses to compute a
        TVL from a stale $1 -- the silent undercount this exists to fix.
        """
        from pegtracker_prices import PriceUnavailable, get_prices

        prices = get_prices()
        ok = True
        for coin in pool.get('coins', []):
            if not isinstance(coin, dict):
                continue
            peg_key = coin.get('peg_key')
            if not peg_key:
                continue  # plain $1 stablecoin, usdPrice already 1.0
            try:
                coin['usdPrice'] = prices.get_price(peg_key)
            except PriceUnavailable as e:
                print(f"⚠️  No PegTracker price for {coin.get('symbol', peg_key)}: {e}")
                self._pegtracker_degraded = True
                ok = False
        return ok

    def degraded_sources(self) -> List[str]:
        """Names of upstream APIs that failed at least one request this run.

        Consumers use this to avoid persisting a run where a source was down —
        missing data coalesces to 0 downstream and is otherwise
        indistinguishable from a real zero.
        """
        clients = {
            "Curve": self.api,
            "StakeDAO": self.stakedao_api,
            "Beefy": self.beefy_api,
            "Convex": self.convex_api,
        }
        degraded = [name for name, client in clients.items()
                    if client and client.degraded]
        # Not a JSONAPIClient, so it carries its own flag. A failed gauge read
        # means period_finish is absent, not that the stream never expires.
        if self._gauge_rpc_degraded:
            degraded.append("EthereumRPC")
        # A failed chain read means a pool's TVL is missing a leg, not zero.
        degraded.extend(sorted(self._onchain_degraded))
        # A missing PegTracker price means a non-$1 token could not be valued.
        if self._pegtracker_degraded:
            degraded.append("PegTrackerPrices")
        if self._convex_fx_degraded:
            degraded.append("ConvexFx")
        return degraded


    def _load_chain_data(self, chain: str):
        """Load all data for a chain into cache"""
        if chain not in self._pools_cache:
            print(f"Loading {chain} data...")
            self._pools_cache[chain] = self.api.get_all_pools(chain)
            self._apys_cache[chain] = self.api.get_base_apys(chain)
            self._volumes_cache[chain] = self.api.get_volumes(chain)
        
        if not self._gauges_cache:
            self._gauges_cache = self.api.get_all_gauges()
    
    def find_pool_by_address(self, chain: str, address: str) -> Optional[Dict]:
        """Find pool by address in the chain data"""
        self._load_chain_data(chain)
        
        pools_data = self._pools_cache.get(chain, {})
        if 'data' not in pools_data or 'poolData' not in pools_data['data']:
            return None
        
        address_lower = address.lower()
        for pool in pools_data['data']['poolData']:
            if isinstance(pool, dict) and pool.get('address', '').lower() == address_lower:
                return pool
        return None
    
    def find_pool_by_name(self, chain: str, name: str) -> Optional[Dict]:
        """Find pool by name or partial name match.

        The match is one-directional: the query must be a substring of the
        pool name (so `steth` finds "Curve.fi ETH/stETH"). The reverse used to
        also match -- pool name being a substring of the query -- which let a
        pool literally named "a" match nearly any string, including a 42-char
        address that had fallen through from a failed address lookup. That
        silently returned the wrong pool's numbers under the queried name.
        """
        self._load_chain_data(chain)

        pools_data = self._pools_cache.get(chain, {})
        if 'data' not in pools_data or 'poolData' not in pools_data['data']:
            return None

        name_lower = name.lower()

        # An address-shaped query is never a pool name. It reaches here only
        # because the exact-address lookup failed, so fuzzy-matching it against
        # names can only produce a wrong answer, never a right one.
        if name_lower.startswith('0x'):
            return None

        for pool in pools_data['data']['poolData']:
            if isinstance(pool, dict):
                pool_name = pool.get('name', '').lower()
                if pool_name and name_lower in pool_name:
                    return pool
        return None
    
    def get_pool_apy_data(self, chain: str, address: str) -> Dict:
        """Get APY data for a specific pool"""
        self._load_chain_data(chain)
        
        apy_data = self._apys_cache.get(chain, {})
        if 'data' not in apy_data or 'baseApys' not in apy_data['data']:
            return {}
        
        address_lower = address.lower()
        # Search through the baseApys array for matching address
        for pool_apy in apy_data['data']['baseApys']:
            if isinstance(pool_apy, dict) and pool_apy.get('address', '').lower() == address_lower:
                return pool_apy
        
        return {}
    
    def get_pool_volume_data(self, chain: str, address: str) -> Dict:
        """Get volume/TVL data for a specific pool"""
        self._load_chain_data(chain)
        
        volume_data = self._volumes_cache.get(chain, {})
        if 'data' not in volume_data:
            return {}
        
        address_lower = address.lower()
        return volume_data['data'].get(address_lower, {})
    
    def get_gauge_rewards(self, chain: str, pool_address: str) -> Dict:
        """Get gauge reward data for a pool"""
        if not self._gauges_cache:
            self._gauges_cache = self.api.get_all_gauges()

        gauges_data = self._gauges_cache.get('data', {})
        pool_address_lower = pool_address.lower()

        for gauge_address, gauge_info in gauges_data.items():
            if isinstance(gauge_info, dict):
                gauge_pool_address = gauge_info.get('swap', '').lower()
                if gauge_pool_address == pool_address_lower:
                    result = dict(gauge_info)
                    result['_gauge_address'] = gauge_address
                    return result

        return {}

    def get_stakedao_data(self, chain: str, pool_address: str) -> Dict:
        """Get StakeDAO strategy data for a pool"""
        if not self.stakedao_api:
            return {}

        # Handle manual StakeDAO data for chains not supported by API
        manual_data = self._get_manual_stakedao_data(chain, pool_address)
        if manual_data:
            return manual_data

        # Map chain name to chain ID for StakeDAO
        chain_mapping = {
            'ethereum': '1',
            'polygon': '137',
            'arbitrum': '42161',
            'optimism': '10',
            'fraxtal': '252'
        }
        chain_id = chain_mapping.get(chain.lower(), '1')

        if chain_id not in self._stakedao_cache:
            self._stakedao_cache[chain_id] = {}

        if pool_address not in self._stakedao_cache[chain_id]:
            strategy = self.stakedao_api.find_strategy_by_address(pool_address, chain_id)
            self._stakedao_cache[chain_id][pool_address] = strategy or {}

        return self._stakedao_cache[chain_id][pool_address]

    @staticmethod
    def _beefy_apy_to_percent(raw_apy) -> Optional[float]:
        """Convert Beefy's decimal APY to a percentage.

        Beefy always reports a fraction (0.077 = 7.7%), so the conversion is
        unconditional. This used to only multiply when raw_apy < 1, which
        reported a 150% vault (raw 1.5) as 1.5% - nothing in the value itself
        distinguishes the two units, so the guess was unfixable in principle.

        Returns None for non-numeric input: "unknown" is honest, whereas
        passing the raw value through would put a string in the export.
        """
        if isinstance(raw_apy, bool) or not isinstance(raw_apy, (int, float)):
            return None
        return raw_apy * 100

    @staticmethod
    def _derive_stakedao_fee(stakedao_data: Dict) -> Optional[float]:
        """Derive StakeDAO's platform fee (%) from the gap between the gross
        Curve gauge range and the net CRV APR StakeDAO reports.

        Returns None when the inputs can't support the division, rather than a
        misleading 0 - a pool with no CRV emissions tells us nothing about fees.
        """
        apr_data = stakedao_data.get('apr') or {}
        boost = apr_data.get('boost')
        min_apr = stakedao_data.get('minApr')
        if not boost or not min_apr:
            return None

        net_crv = None
        for detail in (apr_data.get('current') or {}).get('details', []):
            if 'CRV APR' in detail.get('label', ''):
                values = detail.get('value') or []
                if values:
                    net_crv = values[0]

        gross_crv = min_apr * boost
        if net_crv is None or gross_crv <= 0:
            return None

        fee_pct = (1 - net_crv / gross_crv) * 100
        # Guard against noise on near-zero emissions producing absurd rates.
        if not 0 <= fee_pct < 100:
            return None
        return round(fee_pct, 2)

    def _derive_gauge_boost(self, chain: str, gauge: str,
                            holder: str) -> Optional[Dict]:
        """Read boost and signed headroom from the gauge and veBoost proxy."""
        # VEBOOST_PROXY and VOTING_ESCROW below are Ethereum contracts. Using
        # them for a same-looking address on another chain is a wrong-chain
        # contract call, not an Ethereum RPC outage.
        if (not self.enable_gauge_rpc or chain.lower() != 'ethereum' or
                not gauge or not holder):
            return None

        from ethereum_onchain import RPCError, RPCTransportError, get_rpc

        try:
            return get_rpc().get_gauge_boost(gauge, holder)
        except RPCTransportError as e:
            print(f"⚠️  Gauge boost read failed for {holder} on {gauge}: {e}")
            self._gauge_rpc_degraded = True
            return None
        except RPCError as e:
            print(f"⚠️  Gauge boost contract read failed for {holder} on {gauge}: {e}")
            return None

    @staticmethod
    def _headroom_usd(derived: Optional[Dict], tvl: Optional[float]) -> Optional[float]:
        """Convert signed gauge-share headroom using the holder's TVL/share."""
        if not derived or tvl is None:
            return None
        balance = derived.get('balance')
        if not balance:
            return None
        return derived['headroom'] * tvl / balance

    def _get_manual_stakedao_data(self, chain: str, pool_address: str) -> Dict:
        """Get manually configured StakeDAO data for pools not in API"""
        # No manual StakeDAO data - only use real API data
        # Placeholder data removed to avoid confusion
        return {}

    def _get_manual_pool_data(self, chain: str, pool_identifier: str) -> Optional[Dict]:
        """Get manually configured pool data for chains not supported by Curve API"""
        # Only return manual data for truly unsupported chains
        # Plasma: Curve deployed Sept 2025, but API doesn't index pools yet
        manual_pools = {
            'monad': {
                '0x942644106b073e30d72c2c5d7529d5c296ea91ab': {
                    'address': '0x942644106b073e30d72c2c5d7529d5c296ea91ab',
                    'name': 'AUSD/USDC/USDT0 (3pool)',
                    'coins': [
                        {
                            'address': '0x00000000efe302beaa2b3e6e1b18d08d69a9012a',
                            'symbol': 'AUSD',
                            'decimals': 6,
                            'poolBalance': 0,
                            'usdPrice': 1.0,
                            'peg_key': 'AUSD_Monad',
                        },
                        {
                            'address': '0x754704bc059f8c67012fed69bc8a327a5aafb603',
                            'symbol': 'USDC',
                            'decimals': 6,
                            'poolBalance': 0,
                            'usdPrice': 1.0,
                        },
                        {
                            'address': '0xe7cd86e13ac4309349f30b3435a9d337750fc82d',
                            'symbol': 'USDT0',
                            'decimals': 6,
                            'poolBalance': 0,
                            'usdPrice': 1.0,
                            'peg_key': 'USDT0',
                        },
                    ],
                },
            },
            'plasma': {
                '0x2d84d79c852f6842abe0304b70bbaa1506add457': {
                    'address': '0x2d84d79c852f6842abe0304b70bbaa1506add457',
                    'name': 'USDT/USDe',
                    'coins': [
                        {
                            'address': '0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb',
                            'symbol': 'USDT',
                            'decimals': 6,
                            'poolBalance': 0,
                            'usdPrice': 1.0
                        },
                        {
                            'address': '0x5d3a1Ff2b6BAb83b63cd9AD0787074081a52ef34',
                            'symbol': 'USDe',
                            'decimals': 18,
                            'poolBalance': 0,
                            'usdPrice': 1.0,
                            'peg_key': 'USDe'
                        }
                    ]
                },
                '0x1e8d78e9b3f0152d54d32904b7933f1cfe439df1': {
                    'address': '0x1e8d78e9b3f0152d54d32904b7933f1cfe439df1',
                    'name': 'USDT/sUSDe',
                    'coins': [
                        {
                            'address': '0xB8CE59FC3717ada4C02eaDF9682A9e934F625ebb',
                            'symbol': 'USDT',
                            'decimals': 6,
                            'poolBalance': 0,
                            'usdPrice': 1.0
                        },
                        {
                            'address': '0x211Cc4DD073734dA055fbF44a2b4667d5E5fE5d2',
                            'symbol': 'sUSDe',
                            'decimals': 18,
                            'poolBalance': 0,
                            'usdPrice': 1.0,
                            'peg_key': 'sUSDe'
                        }
                    ]
                }
            }
        }

        chain_data = manual_pools.get(chain.lower(), {})
        pool_address = pool_identifier.lower()
        return chain_data.get(pool_address)

    def get_beefy_data(self, chain: str, pool_address: str) -> Dict:
        """Get Beefy vault data for a pool"""
        if not self.beefy_api:
            return {}

        if chain not in self._beefy_cache:
            self._beefy_cache[chain] = {}

        if pool_address not in self._beefy_cache[chain]:
            vault = self.beefy_api.find_curve_vault_by_address(pool_address, chain)
            self._beefy_cache[chain][pool_address] = vault or {}

        return self._beefy_cache[chain][pool_address]

    def get_convex_pool_data(self, pool_address: str) -> Dict:
        """Get Convex data for a pool"""
        if not self.convex_api:
            return {}

        if pool_address not in self._convex_cache:
            self._convex_cache[pool_address] = self.convex_api.get_convex_data(pool_address)

        return self._convex_cache[pool_address]

    def get_pool_data(self, chain: str, pool_identifier: str,
                      stakedao_enabled: bool = None,
                      beefy_enabled: bool = None,
                      convex_enabled: bool = None,
                      convex_fx_enabled: bool = False) -> Optional[PoolData]:
        """Get comprehensive pool data by address or name"""
        # Check for manual pool data first (for chains not supported by Curve API)
        manual_pool = self._get_manual_pool_data(chain, pool_identifier)
        if manual_pool:
            pool = manual_pool
        else:
            # Try to find by address first
            pool = self.find_pool_by_address(chain, pool_identifier)

            # If not found, try by name
            if not pool:
                pool = self.find_pool_by_name(chain, pool_identifier)

            if not pool:
                print(f"Pool '{pool_identifier}' not found on {chain}")
                return None
        
        pool_address = pool['address']
        
        # Get APY data
        apy_data = self.get_pool_apy_data(chain, pool_address)
        base_apy = 0
        if apy_data:
            # Use daily APY if available, otherwise weekly
            daily_apy = apy_data.get('latestDailyApyPcent', 0)
            weekly_apy = apy_data.get('latestWeeklyApyPcent', 0)
            base_apy = daily_apy if daily_apy > 0 else weekly_apy
        
        # Get volume/TVL data
        volume_data = self.get_pool_volume_data(chain, pool_address)
        tvl = volume_data.get('usdTotal', 0)

        # Manual-config chains (Plasma/Monad) whose balances come from an
        # on-chain read and whose non-$1 coins get priced below. When pricing
        # fails, the naive amount-sum must NOT be used as a fallback -- it is
        # the very undercount we are removing -- so TVL is left for the sanity
        # gate to reject.
        manual_pricing_failed = False

        # Fetch on-chain data for Plasma pools
        if chain.lower() == 'plasma' and PLASMA_ONCHAIN_AVAILABLE and 'coins' in pool:
            try:
                fetcher = get_plasma_fetcher()
                tokens = [{'symbol': coin['symbol'], 'decimals': coin['decimals']} for coin in pool['coins']]
                onchain_data = fetcher.get_pool_data(pool_address, tokens)
                # Deliberately NOT onchain_data['tvl']: that sums token amounts
                # as if each were $1. TVL is computed from priced balances below.
                for i, coin in enumerate(pool['coins']):
                    if i < len(onchain_data['balances']):
                        coin['poolBalance'] = onchain_data['coin_amounts'][i]
            except Exception as e:
                # Reachable since plasma_onchain stopped returning '0x0' on
                # failure. TVL stays 0 here, which the sanity gate rejects
                # rather than persisting -- but the run must also be marked
                # degraded so cron sees a non-zero exit.
                print(f"Warning: Failed to fetch on-chain data for Plasma pool: {e}")
                self._onchain_degraded.add("PlasmaRPC")
                manual_pricing_failed = True

        # Fetch on-chain data for Monad pools
        if chain.lower() == 'monad' and MONAD_ONCHAIN_AVAILABLE and 'coins' in pool:
            try:
                fetcher = get_monad_fetcher()
                tokens = [{'symbol': coin['symbol'], 'decimals': coin['decimals']} for coin in pool['coins']]
                onchain_data = fetcher.get_pool_data(pool_address, tokens)
                # See the Plasma branch: naive amount-sum deliberately unused.
                for i, coin in enumerate(pool['coins']):
                    if i < len(onchain_data['balances']):
                        coin['poolBalance'] = onchain_data['coin_amounts'][i]
            except Exception as e:
                print(f"Warning: Failed to fetch on-chain data for Monad pool: {e}")
                self._onchain_degraded.add("MonadRPC")
                manual_pricing_failed = True

        # Price non-$1 coins from PegTracker before TVL is computed from
        # usdPrice below. A declared peg_key that cannot be priced fails the
        # whole pool loudly rather than leaving a stale $1.
        if chain.lower() in ('plasma', 'monad') and 'coins' in pool and not manual_pricing_failed:
            if not self._apply_pegtracker_prices(chain, pool):
                manual_pricing_failed = True

        # If no TVL from volume API, calculate from priced pool balances. Skip
        # when manual pricing failed: recomputing here from the stale usdPrice
        # would resurrect the plausible-but-wrong TVL we are refusing to report.
        if tvl == 0 and 'coins' in pool and not manual_pricing_failed:
            tvl = 0
            for coin in pool['coins']:
                if isinstance(coin, dict):
                    balance = float(coin.get('poolBalance', 0))
                    price = float(coin.get('usdPrice', 0))
                    decimals = int(coin.get('decimals', 18))
                    coin_value = (balance / (10 ** decimals)) * price
                    tvl += coin_value
        
        # Get gauge rewards
        gauge_data = self.get_gauge_rewards(chain, pool_address)
        crv_apy = 0
        crv_future_apy = None

        # Curve's own gauge incentives are the primary source. StakeDAO is
        # only a fallback below, for pools Curve does not report.
        other_rewards = self._enrich_rewards_with_expiry(
            chain, parse_gauge_rewards(pool))

        if gauge_data:
            # Current rate, with the next-period projection kept separate
            # rather than substituted for it.
            crv_apy, crv_future_apy = select_crv_apy(gauge_data)
            if crv_apy is None:
                crv_apy = 0

            # Sidechain gauges report an aggregate instead of a per-token
            # breakdown. Only use it when gaugeRewards gave us nothing, or it
            # would double-count the same incentives.
            side_chain_rewards_apy = gauge_data.get('sideChainRewardsApy', 0)
            if not other_rewards and side_chain_rewards_apy > 0:
                other_rewards.append({
                    'token': 'Side Chain Rewards',
                    'apy': side_chain_rewards_apy * 100,
                    'active': True,
                    'source': 'curve_sidechain',
                })
        
        # Get coin information and calculate ratios
        coins = []
        coin_ratios = []
        eth_amounts = []
        coin_amounts = []
        coin_prices = []
        coin_addresses = []
        if 'coins' in pool:
            total_usd_value = 0
            coin_values = []

            # First pass: calculate USD values and ETH amounts
            for coin in pool['coins']:
                if isinstance(coin, dict):
                    symbol = coin.get('symbol', 'Unknown')
                    balance = float(coin.get('poolBalance', 0))
                    decimals = int(coin.get('decimals', 18))
                    price = float(coin.get('usdPrice', 0))

                    readable_balance = balance / (10 ** decimals)
                    usd_value = readable_balance * price
                    total_usd_value += usd_value

                    coins.append(symbol)
                    coin_values.append({
                        'symbol': symbol,
                        'balance': readable_balance,
                        'usd_value': usd_value,
                        'price': price
                    })

                    # Store individual amounts and prices
                    coin_amounts.append(readable_balance)
                    coin_prices.append(price)
                    coin_addresses.append(coin.get('address'))

                    # Store ETH amounts (always store, will be filtered later if needed)
                    eth_amounts.append(f"{symbol}: {readable_balance:.4f}")
                else:
                    coins.append(str(coin))

            # Second pass: calculate ratios
            for coin_data in coin_values:
                if total_usd_value > 0:
                    ratio = (coin_data['usd_value'] / total_usd_value) * 100
                    coin_ratios.append(f"{coin_data['symbol']}: {ratio:.1f}%")
                else:
                    coin_ratios.append(f"{coin_data['symbol']}: 0.0%")

        # Get StakeDAO data if enabled
        stakedao_apy = None
        stakedao_tvl = None
        stakedao_boost = None
        stakedao_boost_headroom_usd = None
        stakedao_fees = None
        stakedao_data = {}

        if self.stakedao_api and (stakedao_enabled if stakedao_enabled is not None else True):
            stakedao_data = self.get_stakedao_data(chain, pool_address)
            if stakedao_data:
                # Extract APY data (v2 API uses current.total instead of projected.total)
                apr_data = stakedao_data.get('apr', {})

                # Try v2 API structure first (current.total)
                current_apr = apr_data.get('current', {})
                if current_apr and 'total' in current_apr:
                    stakedao_apy = current_apr['total']
                else:
                    # Fallback to v1 API structure (projected.total)
                    projected_apr = apr_data.get('projected', {})
                    if projected_apr and 'total' in projected_apr:
                        stakedao_apy = projected_apr['total']

                # Extract TVL
                stakedao_tvl = stakedao_data.get('tvl')

                # Derive boost from the same gauge state that determines CRV
                # emissions.  The gauge uses delegation-adjusted veCRV via
                # VEBOOST_PROXY, not the locker's raw VotingEscrow balance.
                gauge = (stakedao_data.get('gaugeAddress') or
                         (stakedao_data.get('gauge') or {}).get('address'))
                derived = self._derive_gauge_boost(
                    chain, gauge, self.STAKEDAO_LOCKER)
                if derived:
                    stakedao_boost = derived['boost']
                    stakedao_boost_headroom_usd = self._headroom_usd(
                        derived, stakedao_tvl)

                # The StakeDAO API exposes no 'fees' key, so derive the platform
                # fee instead. Reported CRV APR is already NET of it, while
                # minApr/maxApr are the gross Curve gauge range, so the fee
                # falls out of the gap: 1 - reported / (minApr * boost).
                # Empirically a flat 16.5% across every pool, but derived
                # rather than hardcoded so a change upstream shows up here.
                # This matters for comparison: our Convex APY is likewise net
                # (we deduct Convex's 17%), so the two are like-for-like.
                stakedao_fees = self._derive_stakedao_fee(stakedao_data)

                # If Curve gauge data doesn't have other rewards, check StakeDAO rewards
                if not other_rewards and 'rewards' in stakedao_data:
                    for reward in stakedao_data['rewards']:
                        if isinstance(reward, dict):
                            token_info = reward.get('token', {})
                            if isinstance(token_info, dict):
                                token_symbol = token_info.get('symbol', 'Unknown')
                                reward_apr = reward.get('apr', 0)

                                # Skip CRV rewards as they're already shown in CRV Rewards column
                                if token_symbol.upper() != 'CRV' and reward_apr > 0:
                                    other_rewards.append({
                                        'token': token_symbol,
                                        'apy': reward_apr,
                                        'active': True,
                                        'source': 'stakedao',
                                    })

        # Get Beefy data if enabled
        beefy_apy = None
        beefy_boost = None
        beefy_tvl = None
        beefy_vault_id = None

        if self.beefy_api and (beefy_enabled if beefy_enabled is not None else True):
            beefy_data = self.get_beefy_data(chain, pool_address)
            if beefy_data:
                # Get vault ID for reference
                beefy_vault_id = beefy_data.get('id')

                # Get APY data (Beefy reports a decimal fraction)
                apy_data = self.beefy_api.get_apy_data()
                if beefy_vault_id and beefy_vault_id in apy_data:
                    beefy_apy = self._beefy_apy_to_percent(apy_data[beefy_vault_id])

                # Get TVL data (already populated in _tvl from vault finding)
                beefy_tvl = beefy_data.get('_tvl')

                # Get boost data (boosts use format "moo_<vault-id>")
                boosts_data = self.beefy_api.get_boosts_data()
                if boosts_data and beefy_vault_id:
                    boost_id_to_find = f"moo_{beefy_vault_id}"
                    for boost in boosts_data:
                        if isinstance(boost, dict) and boost.get('id') == boost_id_to_find:
                            # Check if boost is active and get reward info
                            if boost.get('status') == 'active':
                                # Boost rewards are typically additional token incentives
                                earned_token = boost.get('earnedToken', 'Unknown')
                                beefy_boost = f"{earned_token} rewards"
                            break

        # Get Convex data if enabled
        convex_apy = None
        convex_tvl = None
        convex_pool_id = None
        convex_boost = None
        convex_boost_headroom_usd = None

        if self.convex_api and (convex_enabled if convex_enabled is not None else True):
            convex_data = self.get_convex_pool_data(pool_address)
            if convex_data:
                convex_apy = convex_data.get('apy')
                convex_tvl = convex_data.get('tvl')
                convex_pool_id = convex_data.get('pool_id')
                # Prefer StakeDAO's exact lending-gauge mapping, with Curve's
                # getAllGauges map as the general fallback.
                gauge = gauge_data.get('_gauge_address') if gauge_data else None
                if stakedao_data:
                    gauge = (stakedao_data.get('gaugeAddress') or
                             (stakedao_data.get('gauge') or {}).get('address') or
                             gauge)
                if gauge:
                    derived = self._derive_gauge_boost(
                        chain, gauge, self.CONVEX_VOTER)
                    if derived:
                        convex_boost = derived['boost']
                        convex_boost_headroom_usd = self._headroom_usd(
                            derived, convex_tvl)

        # Convex f(x) is an exact, separately qualified producer. Never fall
        # through to the ordinary Convex Curve API: that API omits this pool
        # and its BaseRewardPool ABI would describe a different reward route.
        convex_fx = None
        if convex_fx_enabled:
            from convex_fx import ConvexFxError, FXSAVE_POOL
            from onchain_rpc import RPCError

            cache_key = pool_address.lower()
            if cache_key not in self._convex_fx_cache:
                try:
                    if chain.lower() != 'ethereum' or cache_key != FXSAVE_POOL:
                        raise ConvexFxError("unsupported Convex f(x) route")
                    source = self.api._make_request(
                        "getPools/ethereum/factory-stable-ng")
                    lp = next((row for row in source.get('data', {}).get('poolData', [])
                               if row.get('address', '').lower() == FXSAVE_POOL), {})
                    self._convex_fx_cache[cache_key] = (
                        self.convex_fx_reader.get_fxsave_rate(
                            pool_tvl_usd=float(lp['usdTotal']),
                            lp_total_supply_raw=int(lp['totalSupply']),
                            lp_source_timestamp_ms=source['generatedTimeMs']))
                except (ConvexFxError, RPCError, KeyError, TypeError, ValueError) as e:
                    print(f"⚠️  Convex f(x) rate unavailable for "
                          f"{pool_address}: {e}")
                    self._convex_fx_degraded = True
                    self._convex_fx_cache[cache_key] = None
            convex_fx = self._convex_fx_cache[cache_key]

        return PoolData(
            name=pool.get('name', 'Unknown'),
            chain=chain,
            address=pool_address,
            tvl=tvl,
            base_apy=base_apy,
            crv_rewards_apy=crv_apy,
            other_rewards=other_rewards,
            crv_rewards_future_apy=crv_future_apy,
            coins=coins,
            coin_ratios=coin_ratios,
            eth_amounts=eth_amounts,
            coin_amounts=coin_amounts,
            coin_prices=coin_prices,
            coin_addresses=coin_addresses,
            stakedao_apy=stakedao_apy,
            stakedao_tvl=stakedao_tvl,
            stakedao_boost=stakedao_boost,
            stakedao_boost_headroom_usd=stakedao_boost_headroom_usd,
            stakedao_fees=stakedao_fees,
            beefy_apy=beefy_apy,
            beefy_boost=beefy_boost,
            beefy_tvl=beefy_tvl,
            beefy_vault_id=beefy_vault_id,
            convex_apy=convex_apy,
            convex_tvl=convex_tvl,
            convex_pool_id=convex_pool_id,
            convex_boost=convex_boost,
            convex_boost_headroom_usd=convex_boost_headroom_usd,
            convex_fx=convex_fx,
            convex_fx_enabled=convex_fx_enabled,
        )
    
    def track_pools(self, pools: List[Dict[str, str]]) -> List[PoolData]:
        """Track multiple pools"""
        results = []
        for pool_info in pools:
            chain = pool_info['chain']
            pool_id = pool_info['pool']
            # Default on: absent data then means the protocol has no market for
            # this pool, not that nobody enabled it. Set the flag to False only
            # to deliberately suppress a protocol we know exists.
            stakedao_enabled = pool_info.get('stakedao_enabled', True)
            beefy_enabled = pool_info.get('beefy_enabled', True)
            convex_enabled = pool_info.get('convex_enabled', True)
            convex_fx_enabled = pool_info.get('convex_fx_enabled', False)

            pool_data = self.get_pool_data(
                chain, pool_id, stakedao_enabled, beefy_enabled,
                convex_enabled, convex_fx_enabled)
            if pool_data:
                results.append(pool_data)

        return results


class GoogleSheetsExporter:
    """Handle Google Sheets export functionality"""
    
    def __init__(self, credentials_file: Optional[str] = None):
        if not SHEETS_AVAILABLE:
            raise ImportError("Google Sheets dependencies not available. Install with: pip install gspread gspread-dataframe google-auth")
        
        self.credentials_file = credentials_file or os.getenv('GOOGLE_CREDENTIALS_FILE')
        # Tabs the shrink guard declined to replace; see export_to_sheets.
        self.last_refused_replaces: List[tuple] = []
        # Failures that were handled and did not raise. Without this they were
        # printed and forgotten, so a run that wrote nothing to Sheets still
        # exited 0 -- the reporting tabs simply froze with no alert.
        self.last_errors: List[str] = []
        self.client = None
    
    def _is_eth_pool(self, pool: PoolData) -> bool:
        """Determine if a pool is ETH-based"""
        eth_tokens = {'eth', 'weth', 'weeth', 'steth', 'reth', 'cbeth', 'sweth', 'frxeth', 'sfrxeth'}
        
        # Check if any coin is an ETH variant
        for coin in pool.coins:
            if coin.lower() in eth_tokens:
                return True
        
        return False
    
    def get_client(self) -> gspread.Client:
        """Get authenticated Google Sheets client"""
        if self.client:
            return self.client
        
        try:
            if self.credentials_file and os.path.exists(self.credentials_file):
                # Use service account
                print(f"🔐 Authenticating with service account: {self.credentials_file}")
                credentials = service_account.Credentials.from_service_account_file(
                    self.credentials_file,
                    scopes=['https://spreadsheets.google.com/feeds', 
                           'https://www.googleapis.com/auth/drive']
                )
                self.client = gspread.authorize(credentials)
                
                # Show service account email for sharing
                with open(self.credentials_file, 'r') as f:
                    creds_info = json.load(f)
                    email = creds_info.get('client_email', 'Unknown')
                    print(f"📧 Service account email: {email}")
                    print("   Share your Google Sheet with this email address")
            else:
                # Use default credentials
                print("🔐 Using default Google credentials")
                creds, project = default(scopes=['https://spreadsheets.google.com/feeds',
                                               'https://www.googleapis.com/auth/drive'])
                self.client = gspread.authorize(creds)
            
            return self.client
            
        except Exception as e:
            raise Exception(f"Google Sheets authentication failed: {e}")
    
    def get_or_create_worksheet(self, spreadsheet: gspread.Spreadsheet, sheet_name: str, max_coins: int = 2) -> gspread.Worksheet:
        """Get existing worksheet or create new one with headers"""
        try:
            worksheet = spreadsheet.worksheet(sheet_name)
            print(f"✅ Found existing sheet: {sheet_name}")
            return worksheet
        except gspread.exceptions.WorksheetNotFound:
            print(f"📝 Creating new sheet: {sheet_name}")

            # Calculate total columns needed
            base_cols = 10  # Date, Time, Pool Name, Coin Ratios, TVL, Base APY, CRV Min/Max, Other Rewards, Address
            coin_cols = max_coins * 2  # Amount and Price for each coin
            integration_cols = 7  # StakeDAO APY, TVL, Boost, Beefy APY, TVL, Convex APY, TVL
            total_cols = base_cols + coin_cols + integration_cols

            worksheet = spreadsheet.add_worksheet(title=sheet_name, rows=1000, cols=total_cols)

            headers = [
                'Date', 'Time', 'Pool Name', 'Coin Ratios (USD Value)',
                'TVL (USD)', 'Base APY (%)', 'CRV Rewards Min (%)', 'CRV Rewards Max (%)',
                'Other Rewards', 'StakeDAO APY (%)', 'StakeDAO TVL (USD)',
                'StakeDAO Boost', 'Beefy APY (%)', 'Beefy TVL (USD)',
                'Convex APY (%)', 'Convex TVL (USD)', 'Address'
            ]

            # Add coin amount and price columns at the end
            for i in range(max_coins):
                headers.extend([
                    f'Coin {i+1} Amount',
                    f'Coin {i+1} Price'
                ])

            worksheet.update(values=[headers], range_name=f'A1:{chr(65+len(headers)-1)}1')
            print(f"📋 Added headers to new sheet")

            return worksheet
    
    def format_data_for_sheets(self, pool_data_list: List[PoolData], max_coins: int = 2) -> pd.DataFrame:
        """Convert pool data to DataFrame format for Google Sheets"""
        now = datetime.now()
        date_str = now.strftime('%Y-%m-%d')
        time_str = now.strftime('%H:%M:%S')

        rows = []
        for pool in pool_data_list:
            # Format CRV rewards
            if isinstance(pool.crv_rewards_apy, list) and len(pool.crv_rewards_apy) >= 2:
                crv_min = pool.crv_rewards_apy[0]
                crv_max = pool.crv_rewards_apy[1]
            elif isinstance(pool.crv_rewards_apy, list) and len(pool.crv_rewards_apy) == 1:
                crv_min = crv_max = pool.crv_rewards_apy[0]
            elif isinstance(pool.crv_rewards_apy, (int, float)):
                crv_min = crv_max = pool.crv_rewards_apy
            else:
                crv_min = crv_max = 0

            # Format other rewards
            other_rewards_str = ""
            if pool.other_rewards:
                rewards_list = [f"{r['token']}: {r['apy']:.2f}%"
                                for r in pool.other_rewards if r.get('active', True)]
                # A pool whose only streams have all expired reads "None",
                # not blank -- blank looks like a formatting glitch.
                other_rewards_str = ", ".join(rewards_list) if rewards_list else "None"
            else:
                other_rewards_str = "None"

            # Asset ratio column should always use percentages (coin_ratios)
            coin_data_str = ", ".join(pool.coin_ratios)

            row = [
                date_str,
                time_str,
                pool.name,
                coin_data_str,
                pool.tvl,
                pool.base_apy,
                crv_min,
                crv_max,
                other_rewards_str,
                pool.stakedao_apy if pool.stakedao_apy is not None else "",
                pool.stakedao_tvl if pool.stakedao_tvl is not None else "",
                pool.stakedao_boost if pool.stakedao_boost is not None else "",
                pool.beefy_apy if pool.beefy_apy is not None else "",
                pool.beefy_tvl if pool.beefy_tvl is not None else "",
                pool.convex_apy if pool.convex_apy is not None else "",
                pool.convex_tvl if pool.convex_tvl is not None else "",
                pool.address
            ]

            # Add coin amounts and prices at the end
            for i in range(max_coins):
                if pool.coin_amounts and i < len(pool.coin_amounts):
                    row.append(pool.coin_amounts[i])
                else:
                    row.append("")

                if pool.coin_prices and i < len(pool.coin_prices):
                    row.append(pool.coin_prices[i])
                else:
                    row.append("")

            rows.append(row)

        # Build column headers
        columns = [
            'Date', 'Time', 'Pool Name', 'Coin Ratios (USD Value)',
            'TVL (USD)', 'Base APY (%)', 'CRV Rewards Min (%)', 'CRV Rewards Max (%)',
            'Other Rewards', 'StakeDAO APY (%)', 'StakeDAO TVL (USD)',
            'StakeDAO Boost', 'Beefy APY (%)', 'Beefy TVL (USD)',
            'Convex APY (%)', 'Convex TVL (USD)', 'Address'
        ]

        # Add coin amount and price columns at the end
        for i in range(max_coins):
            columns.extend([
                f'Coin {i+1} Amount',
                f'Coin {i+1} Price'
            ])

        return pd.DataFrame(rows, columns=columns)
    
    def export_to_sheets(self, pool_data_list: List[PoolData], 
                        spreadsheet_id: Optional[str] = None, 
                        spreadsheet_name: Optional[str] = None,
                        append_data: bool = True,
                        force_replace: bool = False) -> None:
        """Export pool data to Google Sheets.

        Tabs whose replace was refused by the shrink guard are recorded in
        last_refused_replaces so the caller can set a non-zero exit code.
        """
        # Reset per run: stale entries would fail every later run.
        self.last_refused_replaces: List[tuple] = []

        if not pool_data_list:
            print("❌ No pool data to export")
            return
        
        client = self.get_client()
        
        # Get spreadsheet
        try:
            if spreadsheet_id:
                spreadsheet = client.open_by_key(spreadsheet_id)
            elif spreadsheet_name:
                spreadsheet = client.open(spreadsheet_name)
            else:
                spreadsheet_name = "Curve Pool Tracker"
                try:
                    spreadsheet = client.open(spreadsheet_name)
                except gspread.exceptions.SpreadsheetNotFound:
                    print(f"📝 Creating new spreadsheet: {spreadsheet_name}")
                    spreadsheet = client.create(spreadsheet_name)
                    print(f"🔗 Spreadsheet URL: https://docs.google.com/spreadsheets/d/{spreadsheet.id}")
            
            print(f"📊 Using spreadsheet: {spreadsheet.title}")
        except Exception as e:
            print(f"❌ Error accessing spreadsheet: {e}")
            self.last_errors.append(f"export_to_sheets: {e}")
            return
        
        # Determine the maximum number of coins across all pools
        max_coins = max(len(p.coins) for p in pool_data_list) if pool_data_list else 2

        # Group pools by chain and asset type (USD vs ETH)
        pools_by_category = {}
        for pool in pool_data_list:
            chain = pool.chain.title()

            # Determine if this is an ETH-based pool
            is_eth_pool = self._is_eth_pool(pool)

            if is_eth_pool:
                category = f"{chain} ETH"
            else:
                category = f"{chain} USD"

            if category not in pools_by_category:
                pools_by_category[category] = []
            pools_by_category[category].append(pool)

        # Export each category to its own worksheet
        for category, pools in pools_by_category.items():
            worksheet = self.get_or_create_worksheet(spreadsheet, category, max_coins=max_coins)

            # Convert to DataFrame with coin amount/price columns
            df = self.format_data_for_sheets(pools, max_coins=max_coins)
            
            if append_data:
                # Append to existing data
                try:
                    existing_data = worksheet.get_all_records()
                    if existing_data:
                        existing_df = pd.DataFrame(existing_data)
                        combined_df = pd.concat([existing_df, df], ignore_index=True)
                    else:
                        combined_df = df
                    
                    # Clear and update with combined data
                    worksheet.clear()
                    set_with_dataframe(worksheet, combined_df, include_index=False)
                    print(f"📈 Appended {len(df)} rows to {category} (total: {len(combined_df)})")
                    
                except Exception as e:
                    print(f"⚠️  Error appending data, replacing instead: {e}")
                    set_with_dataframe(worksheet, df, include_index=False)
                    print(f"📝 Replaced data in {category} with {len(df)} rows")
            else:
                # Replace all data, unless doing so would destroy most of the
                # tab -- that is far more likely to be a partial run than a
                # real shrink, and clear() is not recoverable.
                try:
                    existing_rows = max(0, len(worksheet.get_all_values()) - 1)
                except Exception as e:
                    # Can't read the tab, so can't judge the shrink. Fail closed.
                    print(f"⚠️  Could not read existing {category} rows ({e}); "
                          f"skipping replace to avoid clobbering it.")
                    self.last_refused_replaces.append((category, -1, len(df)))
                    continue

                if is_suspicious_shrink(existing_rows, len(df)) and not force_replace:
                    print(f"\n🛑 Refusing to replace {category}: would drop "
                          f"{existing_rows} rows to {len(df)}.")
                    print(f"   If this shrink is real, re-run with --force-replace.")
                    self.last_refused_replaces.append((category, existing_rows, len(df)))
                    continue

                worksheet.clear()
                set_with_dataframe(worksheet, df, include_index=False)
                print(f"📝 Updated {category} with {len(df)} pools "
                      f"(was {existing_rows})")

        # Don't report success when a tab was left stale -- a green checkmark
        # over a refused replace is how this class of bug stays invisible.
        if self.last_refused_replaces:
            refused = ", ".join(name for name, _, _ in self.last_refused_replaces)
            print(f"\n⚠️  Exported {len(pool_data_list)} pools, but left "
                  f"{len(self.last_refused_replaces)} tab(s) unchanged: {refused}")
            print("   That data is now stale. Re-run with --force-replace if "
                  "the shrink was intended.")
        else:
            print(f"✅ Successfully exported {len(pool_data_list)} pools to Google Sheets")

    def _cleanup_old_log_data(
        self,
        worksheet: gspread.Worksheet,
        days_to_keep: int = 30
    ) -> int:
        """
        Remove log entries older than specified days.

        Args:
            worksheet: The Log worksheet to clean
            days_to_keep: Number of days of history to retain (default: 30)

        Returns:
            Number of rows deleted
        """
        from datetime import timedelta

        try:
            # Get all values from the sheet
            all_values = worksheet.get_all_values()

            if len(all_values) <= 1:
                # Only header row or empty sheet
                return 0

            # First row is headers, keep it
            headers = all_values[0]
            data_rows = all_values[1:]

            # Calculate cutoff date
            cutoff_date = datetime.now() - timedelta(days=days_to_keep)

            # Filter rows to keep
            rows_to_keep = []
            rows_deleted = 0

            for row in data_rows:
                if not row or len(row) < 2:
                    continue

                # Date is in column 0, Time is in column 1
                date_str = row[0]
                time_str = row[1]
                try:
                    # Parse date and time (format: 'YYYY-MM-DD' and 'HH:MM:SS')
                    timestamp_str = f"{date_str} {time_str}"
                    row_timestamp = datetime.strptime(timestamp_str, '%Y-%m-%d %H:%M:%S')

                    if row_timestamp >= cutoff_date:
                        rows_to_keep.append(row)
                    else:
                        rows_deleted += 1
                except (ValueError, IndexError):
                    # Keep rows with malformed timestamps to be safe
                    rows_to_keep.append(row)

            # Only rewrite if we're deleting rows
            if rows_deleted > 0:
                # Clear the sheet
                worksheet.clear()

                # Rewrite with headers + filtered data
                new_data = [headers] + rows_to_keep
                worksheet.update(values=new_data, range_name='A1')

                print(f"🗑️  Cleaned up {rows_deleted} old rows (keeping last {days_to_keep} days)")

            return rows_deleted

        except Exception as e:
            # The cleanup clears before it writes, so a failure here can
            # leave the Log sheet emptied. Never downgrade it to a warning.
            print(f"⚠️  Warning: Could not cleanup old log data: {e}")
            self.last_errors.append(f"log cleanup: {e}")
            return 0

    def export_to_log_sheet(
        self,
        pool_data_list: List[PoolData],
        spreadsheet_id: Optional[str] = None,
        spreadsheet_name: Optional[str] = None,
        days_to_keep: int = 30
    ) -> None:
        """
        Export pool data to 'Log' sheet for time-series tracking.

        Creates multiple rows per timestamp (one row per pool) with consistent columns.
        Format: Date | Time | Pool Name | Coin Ratios | TVL | Base APY | CRV Min | CRV Max | ...

        Automatically cleans up rows older than specified days to keep sheet performant.

        Args:
            pool_data_list: List of pool data to log
            spreadsheet_id: Optional spreadsheet ID
            spreadsheet_name: Optional spreadsheet name (defaults to "Curve Pool Tracker")
            days_to_keep: Number of days of history to retain (default: 30)
        """
        if not pool_data_list:
            print("⚠️  No pool data to log")
            return

        client = self.get_client()

        # Get spreadsheet
        try:
            if spreadsheet_id:
                spreadsheet = client.open_by_key(spreadsheet_id)
            elif spreadsheet_name:
                spreadsheet = client.open(spreadsheet_name)
            else:
                spreadsheet_name = "Curve Pool Tracker"
                spreadsheet = client.open(spreadsheet_name)

            print(f"📊 Logging to spreadsheet: {spreadsheet.title}")
        except Exception as e:
            print(f"❌ Error accessing spreadsheet for log: {e}")
            self.last_errors.append(f"export_to_log_sheet: {e}")
            return

        # Sort pools consistently (by chain, then name)
        sorted_pools = sorted(pool_data_list, key=lambda p: (p.chain, p.name))

        # Get or create Log sheet
        sheet_name = "Log"
        try:
            worksheet = spreadsheet.worksheet(sheet_name)
            print(f"✅ Found existing Log sheet")
        except gspread.exceptions.WorksheetNotFound:
            print(f"📝 Creating new Log sheet")

            worksheet = spreadsheet.add_worksheet(
                title=sheet_name,
                rows=10000,  # More rows since we'll have multiple per timestamp
                cols=20
            )

            # Build headers (same format as individual category sheets)
            headers = [
                'Date', 'Time', 'Pool Name', 'Chain', 'Coin Ratios (USD Value)',
                'TVL (USD)', 'Base APY (%)', 'CRV Rewards Min (%)', 'CRV Rewards Max (%)',
                'Other Rewards', 'StakeDAO APY (%)', 'StakeDAO TVL (USD)',
                'StakeDAO Boost', 'Beefy APY (%)', 'Beefy TVL (USD)',
                'Convex APY (%)', 'Convex TVL (USD)', 'Address'
            ]

            # Write headers
            worksheet.update(values=[headers], range_name=f'A1')
            print(f"📋 Created Log sheet with headers")

        # Cleanup old data (keep only last N days)
        self._cleanup_old_log_data(worksheet, days_to_keep=days_to_keep)

        # Build data rows (one per pool)
        now = datetime.now()
        date_str = now.strftime('%Y-%m-%d')
        time_str = now.strftime('%H:%M:%S')

        rows_to_append = []
        for pool in sorted_pools:
            # Parse CRV rewards
            if isinstance(pool.crv_rewards_apy, list) and len(pool.crv_rewards_apy) >= 2:
                crv_min = pool.crv_rewards_apy[0]
                crv_max = pool.crv_rewards_apy[1]
            elif isinstance(pool.crv_rewards_apy, list) and len(pool.crv_rewards_apy) == 1:
                crv_min = crv_max = pool.crv_rewards_apy[0]
            elif isinstance(pool.crv_rewards_apy, (int, float)):
                crv_min = crv_max = pool.crv_rewards_apy
            else:
                crv_min = crv_max = 0

            # Format other rewards
            other_rewards_str = ""
            if pool.other_rewards:
                rewards_list = [f"{r['token']}: {r['apy']:.2f}%"
                                for r in pool.other_rewards if r.get('active', True)]
                # A pool whose only streams have all expired reads "None",
                # not blank -- blank looks like a formatting glitch.
                other_rewards_str = ", ".join(rewards_list) if rewards_list else "None"
            else:
                other_rewards_str = "None"

            # Format coin ratios
            coin_ratios_str = ", ".join(pool.coin_ratios)

            row = [
                date_str,
                time_str,
                pool.name,
                pool.chain.title(),
                coin_ratios_str,
                pool.tvl,
                pool.base_apy,
                crv_min,
                crv_max,
                other_rewards_str,
                pool.stakedao_apy if pool.stakedao_apy is not None else "",
                pool.stakedao_tvl if pool.stakedao_tvl is not None else "",
                pool.stakedao_boost if pool.stakedao_boost is not None else "",
                pool.beefy_apy if pool.beefy_apy is not None else "",
                pool.beefy_tvl if pool.beefy_tvl is not None else "",
                pool.convex_apy if pool.convex_apy is not None else "",
                pool.convex_tvl if pool.convex_tvl is not None else "",
                pool.address
            ]
            rows_to_append.append(row)

        # Insert rows at top (after headers) - newest data first
        try:
            if rows_to_append:
                worksheet.insert_rows(rows_to_append, row=2, value_input_option='USER_ENTERED')
                print(f"✅ Logged {len(rows_to_append)} pool snapshots at {date_str} {time_str}")
        except Exception as e:
            print(f"❌ Error appending to Log sheet: {e}")
            self.last_errors.append(f"log append: {e}")


def format_currency(amount: float) -> str:
    """Format currency with appropriate suffixes"""
    if amount >= 1_000_000_000:
        return f"${amount/1_000_000_000:.2f}B"
    elif amount >= 1_000_000:
        return f"${amount/1_000_000:.2f}M"
    elif amount >= 1_000:
        return f"${amount/1_000:.2f}K"
    else:
        return f"${amount:.2f}"


def print_results(pool_data_list: List[PoolData]):
    """Print results in tabular format"""
    if not pool_data_list:
        print("No pool data found.")
        return

    # Check if any pools have StakeDAO or Beefy data to determine if we need extra columns
    has_stakedao = any(p.stakedao_apy is not None or p.stakedao_tvl is not None for p in pool_data_list)
    has_beefy = any(p.beefy_apy is not None or p.beefy_tvl is not None for p in pool_data_list)
    has_convex = any(p.convex_apy is not None or p.convex_tvl is not None for p in pool_data_list)

    # Determine the maximum number of coins across all pools
    max_coins = max(len(p.coins) for p in pool_data_list) if pool_data_list else 0

    headers = [
        "Pool Name",
        "Chain",
        "Coins",
        "Coin Ratios (USD Value)",
        "TVL",
        "Base APY (%)",
        "CRV Rewards (%)",
        "Other Rewards (%)"
    ]

    # Add StakeDAO columns if any pool has StakeDAO data
    if has_stakedao:
        headers.extend([
            "StakeDAO APY (%)",
            "StakeDAO TVL",
            "StakeDAO Boost"
        ])

    # Add Beefy columns if any pool has Beefy data
    if has_beefy:
        headers.extend([
            "Beefy APY (%)",
            "Beefy TVL"
        ])

    # Add Convex columns if any pool has Convex data
    if has_convex:
        headers.extend([
            "Convex APY (%)",
            "Convex TVL"
        ])

    # Add address column
    headers.append("Address")

    # Add dynamic coin amount and price columns at the end
    for i in range(max_coins):
        headers.extend([
            f"Coin {i+1} Amount",
            f"Coin {i+1} Price"
        ])
    
    rows = []
    for pool in pool_data_list:
        # Format CRV rewards as range if it's a list, otherwise as single value
        # Curve API can return [None, None] when gauge data is missing — filter those out
        crv_vals = pool.crv_rewards_apy
        if isinstance(crv_vals, list):
            crv_vals = [v for v in crv_vals if isinstance(v, (int, float))]
        if isinstance(crv_vals, list) and len(crv_vals) >= 2:
            crv_rewards_str = f"{crv_vals[0]:.2f} - {crv_vals[1]:.2f}"
        elif isinstance(crv_vals, list) and len(crv_vals) == 1:
            crv_rewards_str = f"{crv_vals[0]:.2f}"
        elif isinstance(crv_vals, (int, float)) and crv_vals > 0:
            crv_rewards_str = f"{crv_vals:.2f}"
        else:
            crv_rewards_str = "0.00"
        
        # Format other rewards
        other_rewards_str = ""
        if pool.other_rewards:
            rewards_list = [f"{r['token']}: {r['apy']:.2f}%"
                            for r in pool.other_rewards if r.get('active', True)]
            # A pool whose only streams have all expired reads "None", not
            # blank -- blank looks like a formatting glitch.
            other_rewards_str = ", ".join(rewards_list) if rewards_list else "None"
        else:
            other_rewards_str = "None"
        
        # Format coins
        coins_str = " / ".join(pool.coins[:3])  # Limit to first 3 coins
        if len(pool.coins) > 3:
            coins_str += "..."
        
        # Format coin ratios
        ratios_str = ", ".join(pool.coin_ratios[:2])  # Limit to first 2 ratios
        if len(pool.coin_ratios) > 2:
            ratios_str += "..."
        
        row = [
            pool.name[:25] + "..." if len(pool.name) > 25 else pool.name,
            pool.chain.title(),
            coins_str,
            ratios_str,
            format_currency(pool.tvl),
            f"{pool.base_apy:.2f}",
            crv_rewards_str,
            other_rewards_str
        ]

        # Add StakeDAO columns if needed
        if has_stakedao:
            stakedao_apy_str = f"{pool.stakedao_apy:.2f}" if pool.stakedao_apy is not None else "N/A"
            stakedao_tvl_str = format_currency(pool.stakedao_tvl) if pool.stakedao_tvl is not None else "N/A"
            stakedao_boost_str = f"{pool.stakedao_boost:.1f}x" if pool.stakedao_boost is not None else "N/A"

            row.extend([
                stakedao_apy_str,
                stakedao_tvl_str,
                stakedao_boost_str
            ])

        # Add Beefy columns if needed
        if has_beefy:
            beefy_apy_str = f"{pool.beefy_apy:.2f}" if pool.beefy_apy is not None else "N/A"
            beefy_tvl_str = format_currency(pool.beefy_tvl) if pool.beefy_tvl is not None else "N/A"

            row.extend([
                beefy_apy_str,
                beefy_tvl_str
            ])

        # Add Convex columns if needed
        if has_convex:
            convex_apy_str = f"{pool.convex_apy:.2f}" if pool.convex_apy is not None else "N/A"
            convex_tvl_str = format_currency(pool.convex_tvl) if pool.convex_tvl is not None else "N/A"

            row.extend([
                convex_apy_str,
                convex_tvl_str
            ])

        # Add address column
        row.append(pool.address)

        # Add coin amount and price columns at the end
        for i in range(max_coins):
            if pool.coin_amounts and i < len(pool.coin_amounts):
                row.append(f"{pool.coin_amounts[i]:,.2f}")
            else:
                row.append("N/A")

            if pool.coin_prices and i < len(pool.coin_prices):
                row.append(f"${pool.coin_prices[i]:,.4f}")
            else:
                row.append("N/A")

        rows.append(row)
    
    print(tabulate(rows, headers=headers, tablefmt="grid"))


def should_auto_export(full_pool_set_run: bool, credentials_exist: bool,
                       sheets_available: bool) -> bool:
    """Decide whether to export to Sheets without an explicit --export-sheets.

    Export replaces a tab's entire contents, so auto-export is only safe when
    the run covered a full pool config. A targeted --pool/--chain run that
    auto-exported would silently replace the whole tab with a one-pool subset.
    Callers pass explicit --export-sheets straight through, bypassing this.
    """
    return full_pool_set_run and credentials_exist and sheets_available


def main():
    # Set when an upstream API failed or the sanity gate rejected a snapshot;
    # drives the exit code so a degraded run is visible to cron.
    data_quality_issues = False

    parser = argparse.ArgumentParser(description="Track Curve Finance pools")
    parser.add_argument('--chain', '-c', default='ethereum',
                       help='Blockchain (default: ethereum)')
    parser.add_argument('--pool', '-p',
                       help='Pool address or name')
    parser.add_argument('--pools', '-P',
                       help='JSON file with pool list')

    # Integration flags are tri-state: True (--x), False (--no-x) or None
    # (unset). --add-pool writes the flag into pools.json only when it is not
    # None, so --no-x is the only way to record an explicit "false" from the
    # CLI; store_true could never express it.
    parser.add_argument('--stakedao', action=argparse.BooleanOptionalAction,
                       default=None, help='Enable StakeDAO data fetching')

    parser.add_argument('--beefy', action=argparse.BooleanOptionalAction,
                       default=None, help='Enable Beefy data fetching')

    parser.add_argument('--convex', action=argparse.BooleanOptionalAction,
                       default=None, help='Enable Convex data fetching')

    parser.add_argument('--gauge-rpc', action=argparse.BooleanOptionalAction,
                       default=True,
                       help='Read reward stream expiry on-chain (default: on)')

    # Google Sheets arguments
    parser.add_argument('--export-sheets', action='store_true',
                       help='Export results to Google Sheets')
    parser.add_argument('--credentials',
                       help='Path to Google service account credentials JSON file')
    parser.add_argument('--sheet-id',
                       help='Google Sheets spreadsheet ID')
    parser.add_argument('--sheet-name',
                       help='Google Sheets spreadsheet name (default: "Curve Pool Tracker")')
    parser.add_argument('--append-data', action='store_true',
                       help='Append to existing data instead of replacing (default: replace)')
    parser.add_argument('--replace-data', action='store_true',
                       help='Replace existing data (same as default behavior)')
    parser.add_argument('--force-replace', action='store_true',
                       help='Replace a sheet tab even if it would drop most of its rows')

    # JSON export arguments
    parser.add_argument('--export-json', action='store_true',
                       help='Export data to JSON and upload to Google Drive')
    parser.add_argument('--json-only', action='store_true', default=True,
                       help='Export to JSON file only (no Drive upload) - enabled by default')
    parser.add_argument('--no-json', action='store_true',
                       help='Disable JSON export')
    parser.add_argument('--drive-folder-id',
                       help='Google Drive folder ID for uploads')
    parser.add_argument('--archive', action='store_true',
                       help='Also create dated archive file')

    # Pool management arguments
    parser.add_argument('--add-pool', nargs=2, metavar=('CHAIN', 'POOL'),
                       help='Add a new pool to track (e.g., --add-pool ethereum 0xabc...)')
    parser.add_argument('--remove-pool', nargs=2, metavar=('CHAIN', 'POOL'),
                       help='Remove a pool from tracking')
    parser.add_argument('--list-pools', action='store_true',
                       help='List all tracked pools')
    parser.add_argument('--pool-stats', action='store_true',
                       help='Show pool tracking statistics')
    parser.add_argument('--comment',
                       help='Comment/description for --add-pool')
    parser.add_argument('--no-validate', action='store_true',
                       help='Skip validation when adding pool')

    args = parser.parse_args()

    # Handle pool management commands first (these exit after executing)
    if args.add_pool or args.remove_pool or args.list_pools or args.pool_stats:
        try:
            from pool_manager import PoolManager
            manager = PoolManager()

            if args.add_pool:
                chain, pool = args.add_pool
                manager.add_pool(
                    chain=chain,
                    pool=pool,
                    comment=args.comment,
                    stakedao_enabled=args.stakedao,
                    beefy_enabled=args.beefy,
                    convex_enabled=args.convex,
                    validate=not args.no_validate
                )
                sys.exit(0)

            if args.remove_pool:
                chain, pool = args.remove_pool
                manager.remove_pool(chain, pool)
                sys.exit(0)

            if args.list_pools:
                pools = manager.list_pools()
                if not pools:
                    print("No pools configured")
                else:
                    print(f"\n📋 Tracked Pools ({len(pools)}):")
                    print("=" * 80)
                    for p in pools:
                        comment = f" - {p['comment']}" if 'comment' in p else ""
                        print(f"  {p['chain']}/{p['pool']}{comment}")
                        if p.get('stakedao_enabled'):
                            print(f"    ✓ StakeDAO enabled")
                        if p.get('beefy_enabled'):
                            print(f"    ✓ Beefy enabled")
                        if p.get('convex_enabled'):
                            print(f"    ✓ Convex enabled")
                    print("=" * 80)
                sys.exit(0)

            if args.pool_stats:
                manager.print_stats()
                sys.exit(0)

        except ImportError:
            print("❌ Error: pool_manager.py not found")
            print("Make sure pool_manager.py is in the same directory")
            sys.exit(1)
        except Exception as e:
            print(f"❌ Pool management error: {e}")
            import traceback
            traceback.print_exc()
            sys.exit(1)

    # Check for StakeDAO, Beefy, and Convex flags in JSON config or CLI
    enable_stakedao = args.stakedao
    enable_beefy = args.beefy
    enable_convex = args.convex

    # Load JSON file early to check for integration config
    pools_config = None
    if args.pools:
        try:
            with open(args.pools, 'r') as f:
                pools_config = json.load(f)
                if isinstance(pools_config, dict):
                    # Config can turn an integration on, but must not override
                    # an explicit --no-x from the command line.
                    if pools_config.get('enable_stakedao') and enable_stakedao is not False:
                        enable_stakedao = True
                    if pools_config.get('enable_beefy') and enable_beefy is not False:
                        enable_beefy = True
                    if pools_config.get('enable_convex') and enable_convex is not False:
                        enable_convex = True
                    pools_config = pools_config.get('pools', [])
        except FileNotFoundError:
            print(f"File {args.pools} not found")
            sys.exit(1)
        except json.JSONDecodeError:
            print(f"Invalid JSON in {args.pools}")
            sys.exit(1)
    elif os.path.exists('pools.json'):
        try:
            with open('pools.json', 'r') as f:
                pools_config = json.load(f)
                if isinstance(pools_config, dict):
                    # Config can turn an integration on, but must not override
                    # an explicit --no-x from the command line.
                    if pools_config.get('enable_stakedao') and enable_stakedao is not False:
                        enable_stakedao = True
                    if pools_config.get('enable_beefy') and enable_beefy is not False:
                        enable_beefy = True
                    if pools_config.get('enable_convex') and enable_convex is not False:
                        enable_convex = True
                    pools_config = pools_config.get('pools', [])
        except (FileNotFoundError, json.JSONDecodeError):
            pools_config = None

    tracker = CurveTracker(enable_stakedao=enable_stakedao, enable_beefy=enable_beefy,
                           enable_convex=enable_convex, enable_gauge_rpc=args.gauge_rpc)

    if enable_stakedao:
        print("🚀 StakeDAO integration enabled")
    if enable_beefy:
        print("🥩 Beefy integration enabled")
    if enable_convex:
        print("🔷 Convex integration enabled")
    
    # Whether this run covered a full pool config. Sheet export replaces tab
    # contents, so a targeted run must never auto-export: it would silently
    # overwrite the full history with a one-pool subset.
    full_pool_set_run = False

    if args.pools and pools_config is not None:
        # Use loaded JSON file
        results = tracker.track_pools(pools_config)
        full_pool_set_run = True
    elif args.pool:
        # Single pool
        pool_data = tracker.get_pool_data(args.chain, args.pool)
        results = [pool_data] if pool_data else []
    else:
        # Default: use pools.json if it exists, otherwise show popular pools
        if pools_config is not None:
            results = tracker.track_pools(pools_config)
            full_pool_set_run = True
            print("📄 Using default pools.json file")
        else:
            popular_pools = [
                {'chain': 'ethereum', 'pool': '3pool'},
                {'chain': 'ethereum', 'pool': 'steth'},
                {'chain': 'ethereum', 'pool': 'frxeth'}
            ]
            results = tracker.track_pools(popular_pools)
            print("📄 Using default popular pools (pools.json not found)")
    
    print_results(results)

    # A run that produced nothing is the worst case, and it used to be the one
    # case that reported clean success: `degraded` was only computed inside the
    # JSON-export branch, which an empty result set never reaches, so a total
    # Curve outage fell off the end of main() at exit 0 and cron logged
    # "Export completed successfully".
    if not results:
        print("\n❌ No pool data was collected -- every pool lookup failed.")
        data_quality_issues = True
    elif full_pool_set_run and len(results) < len(pools_config or []):
        # Partial coverage: pools that dropped out are silently absent from
        # the export, and the shrink guard cannot see a category that
        # vanished entirely. Only meaningful when the run was supposed to
        # cover the whole config -- a targeted --pool run legitimately
        # returns fewer results than pools.json has entries.
        missing = len(pools_config) - len(results)
        print(f"\n⚠️  {missing} of {len(pools_config)} configured pools "
              f"returned no data and are missing from this export.")
        data_quality_issues = True

    # Export to Google Sheets (auto-export if credentials available, or if explicitly requested)
    auto_export = False
    
    # Check if we should auto-export (credentials file exists and no explicit --export-sheets flag)
    if not args.export_sheets:
        credentials_file = args.credentials or os.getenv('GOOGLE_CREDENTIALS_FILE') or 'Google Credentials.json'
        credentials_exist = os.path.exists(credentials_file)
        if should_auto_export(full_pool_set_run, credentials_exist, SHEETS_AVAILABLE):
            auto_export = True
            args.credentials = credentials_file  # Ensure we use the found credentials file
        elif credentials_exist and SHEETS_AVAILABLE:
            # Never silently replace a sheet tab with a partial result set.
            print("\n📊 Skipping Google Sheets auto-export: this run covered a "
                  "subset of pools, and export replaces the whole tab.")
            print("   Pass --export-sheets to export anyway.")
    
    if args.export_sheets or auto_export:
        if not SHEETS_AVAILABLE:
            print("\n❌ Google Sheets functionality not available.")
            print("Install dependencies with: pip install gspread gspread-dataframe google-auth")
            if args.export_sheets:  # Only exit if explicitly requested
                sys.exit(1)
        elif not results:
            print("\n❌ No data to export to Google Sheets")
            if args.export_sheets:  # Only exit if explicitly requested
                sys.exit(1)
        else:
            try:
                if auto_export:
                    print(f"\n📊 Auto-exporting to Google Sheets (credentials found)...")
                else:
                    print(f"\n📊 Exporting to Google Sheets...")
                
                exporter = GoogleSheetsExporter(args.credentials)
                # Default behavior: replace data (clear previous)
                # Only append if explicitly requested with --append-data
                append_data = args.append_data
                
                exporter.export_to_sheets(
                    results,
                    spreadsheet_id=args.sheet_id,
                    spreadsheet_name=args.sheet_name,
                    append_data=append_data,
                    force_replace=args.force_replace
                )

                # A refused replace leaves that tab stale, which cron must see.
                if exporter.last_refused_replaces:
                    data_quality_issues = True

                # Also export to Log sheet for time-series tracking
                exporter.export_to_log_sheet(
                    results,
                    spreadsheet_id=args.sheet_id,
                    spreadsheet_name=args.sheet_name
                )

                # Failures the exporter handled without raising still mean
                # data did not reach the sheet.
                if exporter.last_errors:
                    for err in exporter.last_errors:
                        print(f"⚠️  Sheets export issue: {err}")
                    data_quality_issues = True
            except Exception as e:
                print(f"\n❌ Failed to export to Google Sheets: {e}")
                print("Make sure you have:")
                print("  1. Valid Google credentials")
                print("  2. Shared the spreadsheet with your service account email")
                print("  3. Proper permissions to create/edit spreadsheets")
                # A failed export leaves the reporting Sheets frozen at their
                # last good values. cron never passes --export-sheets, so
                # gating this on it meant a revoked service account produced
                # a clean exit 0 every hour, indefinitely, with no alert.
                data_quality_issues = True
                if args.export_sheets:  # Only exit if explicitly requested
                    sys.exit(1)
                else:
                    print("💡 Auto-export failed; run marked degraded, "
                          "continuing with terminal output...")

    # Export to JSON (and optionally upload to Google Drive)
    # JSON export is enabled by default unless --no-json is specified
    if (args.export_json or args.json_only) and not args.no_json:
        if not results:
            print("\n❌ No data to export to JSON")
        else:
            try:
                print(f"\n📦 Exporting to JSON...")

                # Import exporter
                from json_exporter import CurveDataExporter, HistoryCorruptedError

                exporter = CurveDataExporter(output_dir="data")

                # Surface upstream failures so a degraded run is recorded as
                # degraded rather than silently persisted as zeros.
                degraded = tracker.degraded_sources()

                # Export main file
                filepath = exporter.export_to_json(results, degraded_sources=degraded)

                # Append to cumulative history
                try:
                    exporter.append_to_history(results, degraded_sources=degraded)
                except HistoryCorruptedError as e:
                    # The history was NOT overwritten -- that is the point.
                    # This run loses its snapshot, which is recoverable; the
                    # months of history it protects are not.
                    print(f"\n🛑 History not updated: {e}")
                    data_quality_issues = True

                # Accumulate: a refused sheet replace earlier in this run is
                # also a data-quality issue and must not be overwritten here.
                data_quality_issues = data_quality_issues or bool(degraded or exporter.last_skipped)

                # Export archive if requested
                if args.archive:
                    archive_path = exporter.export_daily_archive(results)
                    print(f"📁 Created archive: {archive_path}")

                # Upload to Drive if --export-json (not --json-only)
                if args.export_json and not args.json_only:
                    try:
                        from drive_uploader import DriveUploader

                        print("📤 Uploading to Google Drive...")

                        credentials_file = args.credentials or os.getenv('GOOGLE_CREDENTIALS_FILE') or 'Google Credentials.json'
                        uploader = DriveUploader(
                            creds_file=credentials_file,
                            folder_id=args.drive_folder_id
                        )

                        # Upload main file
                        result = uploader.upload_json(filepath, "curve_pools_latest.json")

                        if result['success']:
                            print(f"✅ JSON data uploaded successfully!")
                            print(f"🔗 Public URL: {result['url']}")
                            print(f"📋 File ID: {result['file_id']}")

                            # Upload archive if created
                            if args.archive:
                                archive_filename = os.path.basename(archive_path)
                                archive_result = uploader.upload_json(archive_path, archive_filename)
                                if archive_result['success']:
                                    print(f"📁 Archive uploaded: {archive_filename}")

                            # Upload history file (cumulative time-series data)
                            history_filepath = os.path.join("data", "curve_pools_history.json")
                            if os.path.exists(history_filepath):
                                history_result = uploader.upload_json(history_filepath, "curve_pools_history.json")
                                if history_result['success']:
                                    print(f"📊 History file uploaded")
                                else:
                                    print(f"⚠️  Warning: History upload failed: {history_result.get('error', 'Unknown error')}")

                            # Cleanup old archives (keep 30 days)
                            deleted = uploader.cleanup_old_archives(days_to_keep=30)
                            if deleted > 0:
                                print(f"🗑️  Cleaned up {deleted} old archive(s)")
                        else:
                            print(f"❌ Upload failed: {result['error']}")
                            sys.exit(1)

                    except ImportError as e:
                        print(f"❌ Error: Missing required libraries for Drive upload")
                        print("Install with: pip install google-api-python-client google-auth")
                        sys.exit(1)
                    except Exception as e:
                        print(f"❌ Failed to upload to Google Drive: {e}")
                        sys.exit(1)
                else:
                    print(f"💾 JSON saved locally: {filepath}")

            except ImportError:
                print("❌ Error: json_exporter.py not found")
                print("Make sure json_exporter.py is in the same directory")
                sys.exit(1)
            except Exception as e:
                print(f"❌ Failed to export JSON: {e}")
                import traceback
                traceback.print_exc()
                sys.exit(1)

    # Exit 2 signals "ran to completion, but some data is missing or was
    # rejected". Distinct from 1 (hard failure) so a monitor can tell a
    # partial outage from a crash. Previously both looked like success.
    if data_quality_issues:
        print("\n⚠️  Run completed with data quality issues (exit code 2)")
        sys.exit(EXIT_DATA_QUALITY)


if __name__ == "__main__":
    main()
