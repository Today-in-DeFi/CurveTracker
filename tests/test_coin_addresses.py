"""Coin identity must survive the trip from Curve's payload to the export."""

import json


def test_coin_details_include_index_aligned_addresses(exporter, make_pool):
    usd3 = '0x056b269eE0B0F5F6D3f0f01f25C738D05e0d5eCc'
    frxusd = '0xCAcd6fd266aF91b8AeD52aCCc382b4e165586E29'
    pool = make_pool(
        name='USD3/frxUSD',
        coins=['USD3', 'frxUSD'],
        coin_amounts=[1_000_000, 1_600_000],
        coin_prices=[1.0, 1.0],
        coin_addresses=[usd3, frxusd],
    )

    path = exporter.export_to_json([pool])
    with open(path) as f:
        details = json.load(f)['pools'][0]['latest']['coin_details']

    assert details[0]['address'] == usd3
    assert details[1]['address'] == frxusd


def test_missing_address_is_explicitly_null(exporter, make_pool):
    pool = make_pool(
        coin_amounts=[1, 2],
        coin_prices=[1.0, 1.0],
        coin_addresses=[],
    )

    path = exporter.export_to_json([pool])
    with open(path) as f:
        details = json.load(f)['pools'][0]['latest']['coin_details']

    assert [coin['address'] for coin in details] == [None, None]
