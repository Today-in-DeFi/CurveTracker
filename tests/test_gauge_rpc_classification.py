from curve_tracker import CurveTracker
from ethereum_onchain import ContractCallError, RPCTransportError


class FailingRPC:
    def __init__(self, error):
        self.error = error

    def get_gauge_boost(self, gauge, holder):
        raise self.error


def test_transport_failure_marks_ethereum_rpc_degraded(monkeypatch):
    monkeypatch.setattr(
        'ethereum_onchain.get_rpc',
        lambda: FailingRPC(RPCTransportError('all endpoints timed out')))
    tracker = CurveTracker()

    assert tracker._derive_gauge_boost('ethereum', '0xgauge', '0xholder') is None
    assert tracker.degraded_sources() == ['EthereumRPC']


def test_contract_failure_does_not_mark_transport_degraded(monkeypatch):
    monkeypatch.setattr(
        'ethereum_onchain.get_rpc',
        lambda: FailingRPC(ContractCallError('empty result')))
    tracker = CurveTracker()

    assert tracker._derive_gauge_boost('ethereum', '0xgauge', '0xholder') is None
    assert tracker.degraded_sources() == []


def test_non_ethereum_gauge_is_not_sent_to_ethereum_rpc(monkeypatch):
    def unexpected_rpc():
        raise AssertionError('Ethereum RPC must not be used for a Fraxtal gauge')

    monkeypatch.setattr('ethereum_onchain.get_rpc', unexpected_rpc)
    tracker = CurveTracker()

    assert tracker._derive_gauge_boost('fraxtal', '0xgauge', '0xholder') is None
    assert tracker.degraded_sources() == []
