import time

import httpx
import respx

from sheet_coin.collector import (
    COINGECKO_COIN_URL,
    COINGECKO_GLOBAL_URL,
    MAX_TRACKED_COINS,
    REQUEST_TTL,
    CryptoDataCollector,
)


def test_get_data_returns_requested_coins():
    collector = CryptoDataCollector()
    collector.data = {
        "bitcoin": {"price": 50000},
        "ethereum": {"price": 3000},
        "global": {"market_cap": 1e12},
    }
    result = collector.get_data(["bitcoin", "ethereum"])
    assert result == {
        "bitcoin": {"price": 50000},
        "ethereum": {"price": 3000},
        "global": {"market_cap": 1e12},
    }


def test_get_data_returns_none_for_uncached_coins():
    collector = CryptoDataCollector()
    collector.data = {"global": {"market_cap": 1e12}}
    result = collector.get_data(["bitcoin"])
    assert result == {"bitcoin": None, "global": {"market_cap": 1e12}}


def test_get_data_filters_global_from_coin_ids():
    collector = CryptoDataCollector()
    collector.data = {"global": {"market_cap": 1e12}}
    collector.get_data(["bitcoin", "global"])
    assert list(collector.requested_coins) == ["bitcoin"]


def test_get_data_drops_least_recently_requested_over_limit():
    collector = CryptoDataCollector()
    collector.get_data([f"coin-{i}" for i in range(MAX_TRACKED_COINS)])
    collector.get_data(["coin-0", "newcoin"])
    assert len(collector.requested_coins) == MAX_TRACKED_COINS
    assert "coin-1" not in collector.requested_coins
    assert "coin-0" in collector.requested_coins
    assert "newcoin" in collector.requested_coins


@respx.mock
async def test_fetch_coin_caches_response():
    url = COINGECKO_COIN_URL.format(coin="bitcoin")
    respx.get(url).respond(
        json={"id": "bitcoin", "market_data": {"current_price": {"usd": 50000}}},
    )
    collector = CryptoDataCollector()
    await collector._fetch_coin("bitcoin")
    assert collector.data["bitcoin"]["id"] == "bitcoin"
    await collector.client.aclose()


@respx.mock
async def test_fetch_global_caches_response():
    respx.get(COINGECKO_GLOBAL_URL).respond(
        json={"data": {"total_market_cap": {"usd": 1e12}}},
    )
    collector = CryptoDataCollector()
    await collector._fetch_global()
    assert collector.data["global"]["data"]["total_market_cap"]["usd"] == 1e12
    await collector.client.aclose()


@respx.mock
async def test_api_call_returns_none_on_http_error():
    respx.get("https://api.example.com/fail").respond(status_code=500)
    collector = CryptoDataCollector()
    result = await collector._api_call("https://api.example.com/fail")
    assert result is None
    await collector.client.aclose()


@respx.mock
async def test_api_call_returns_none_on_network_error():
    respx.get("https://api.example.com/fail").mock(
        side_effect=httpx.ConnectError("connection refused")
    )
    collector = CryptoDataCollector()
    result = await collector._api_call("https://api.example.com/fail")
    assert result is None
    await collector.client.aclose()


@respx.mock
async def test_update_all_fetches_coins_and_global():
    coin_url = COINGECKO_COIN_URL.format(coin="bitcoin")
    respx.get(coin_url).respond(json={"id": "bitcoin"})
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector = CryptoDataCollector()
    collector.get_data(["bitcoin"])
    await collector._update_all()
    assert "bitcoin" in collector.data
    assert "global" in collector.data
    await collector.client.aclose()


@respx.mock
async def test_update_all_polls_coins_from_separate_requests():
    bitcoin = respx.get(COINGECKO_COIN_URL.format(coin="bitcoin")).respond(json={})
    ethereum = respx.get(COINGECKO_COIN_URL.format(coin="ethereum")).respond(json={})
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector = CryptoDataCollector()
    collector.get_data(["bitcoin"])
    collector.get_data(["ethereum", "ethereum"])
    await collector._update_all()
    assert bitcoin.call_count == 1
    assert ethereum.call_count == 1
    await collector.client.aclose()


@respx.mock
async def test_update_all_stops_polling_expired_coins():
    bitcoin = respx.get(COINGECKO_COIN_URL.format(coin="bitcoin")).respond(json={})
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector = CryptoDataCollector()
    collector.get_data(["bitcoin"])
    collector.requested_coins["bitcoin"] = time.monotonic() - REQUEST_TTL - 1
    await collector._update_all()
    assert bitcoin.call_count == 0
    assert "bitcoin" not in collector.requested_coins
    await collector.client.aclose()


@respx.mock
async def test_update_all_skips_coin_evicted_during_cycle():
    collector = CryptoDataCollector()

    async def fetch(coin):
        fetched.append(coin)
        collector.requested_coins.pop("ethereum", None)

    fetched = []
    collector._fetch_coin = fetch
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector.get_data(["bitcoin", "ethereum"])
    await collector._update_all()
    assert fetched == ["bitcoin"]
    await collector.client.aclose()


@respx.mock
async def test_update_all_continues_after_invalid_coin_id():
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector = CryptoDataCollector()
    collector.get_data(["bad\x00coin"])
    await collector._update_all()
    assert "global" in collector.data
    await collector.client.aclose()


@respx.mock
async def test_update_all_continues_after_non_json_response():
    respx.get(COINGECKO_COIN_URL.format(coin="bitcoin")).respond(html="<html></html>")
    respx.get(COINGECKO_COIN_URL.format(coin="ethereum")).respond(json={"id": "eth"})
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector = CryptoDataCollector()
    collector.get_data(["bitcoin", "ethereum"])
    await collector._update_all()
    assert "bitcoin" not in collector.data
    assert collector.data["ethereum"] == {"id": "eth"}
    assert "global" in collector.data
    await collector.client.aclose()


@respx.mock
async def test_is_stale_until_global_data_refreshes():
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector = CryptoDataCollector(timeout=1, polling_interval=1)
    assert not collector.is_stale()
    collector.last_refresh -= 100
    assert collector.is_stale()
    await collector._fetch_global()
    assert not collector.is_stale()
    await collector.client.aclose()


@respx.mock
async def test_start_creates_polling_task():
    respx.get(COINGECKO_GLOBAL_URL).respond(json={"data": {}})
    collector = CryptoDataCollector(polling_interval=3600)
    await collector.start()
    assert collector._task is not None
    assert not collector._task.done()
    await collector.stop()
    assert collector._task.done()
