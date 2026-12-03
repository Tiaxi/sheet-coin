"""Background collector that polls CoinGecko for cryptocurrency data."""

import asyncio
import contextlib
import logging
import time

import httpx

logger = logging.getLogger(__name__)

COINGECKO_COIN_URL = (
    "https://api.coingecko.com/api/v3/coins/{coin}"
    "?localization=false&tickers=false&market_data=true"
    "&community_data=false&developer_data=false&sparkline=false"
)
COINGECKO_GLOBAL_URL = "https://api.coingecko.com/api/v3/global"
POLLING_DELAY = 0.1
# A coin stays in the polling schedule this long after its last request.
REQUEST_TTL = 3600
# Upper bound on polled coins; the least recently requested are dropped first.
MAX_TRACKED_COINS = 100
# Health turns stale after this many polling intervals without fresh global data.
STALE_AFTER_INTERVALS = 5


class CryptoDataCollector:
    """Periodically fetches coin and global market data from CoinGecko."""

    def __init__(self, timeout: int = 60, polling_interval: int = 45) -> None:
        """Initialize with HTTP timeout and polling interval in seconds."""
        self.data: dict = {}
        # Coin ID -> monotonic time of its last request, oldest first.
        self.requested_coins: dict[str, float] = {}
        self.client = httpx.AsyncClient(timeout=timeout)
        self.timeout = timeout
        self.polling_interval = polling_interval
        self.last_refresh = time.monotonic()
        self._task: asyncio.Task | None = None

    async def _fetch_coin(self, coin: str) -> None:
        url = COINGECKO_COIN_URL.format(coin=coin)
        data = await self._api_call(url)
        if data:
            self.data[coin] = data

    async def _fetch_global(self) -> None:
        data = await self._api_call(COINGECKO_GLOBAL_URL)
        if data:
            self.data["global"] = data
            self.last_refresh = time.monotonic()

    async def _api_call(self, url: str) -> dict | None:
        try:
            resp = await self.client.get(url)
            resp.raise_for_status()
            data = resp.json()
            await asyncio.sleep(POLLING_DELAY)
        except httpx.HTTPError, httpx.InvalidURL, ValueError:
            logger.exception("API call failed: %s", url)
            return None
        else:
            return data

    async def start(self) -> None:
        """Start the background polling loop."""
        self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        """Stop polling and close the HTTP client."""
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await self.client.aclose()

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self._update_all()
            except Exception:
                logger.exception("Error during coin data update")
            await asyncio.sleep(self.polling_interval)

    async def _update_all(self) -> None:
        start = time.monotonic()
        logger.info("Updating coin data")
        for coin in list(self.requested_coins):
            requested_at = self.requested_coins.get(coin)
            if requested_at is None:
                continue
            if requested_at < time.monotonic() - REQUEST_TTL:
                del self.requested_coins[coin]
            else:
                await self._fetch_coin(coin)
        await self._fetch_global()
        elapsed = time.monotonic() - start
        logger.info("Coin data update complete (%.3fs)", elapsed)

    def is_stale(self) -> bool:
        """Return True if global data has not refreshed for several intervals."""
        max_age = STALE_AFTER_INTERVALS * self.polling_interval + self.timeout
        return time.monotonic() - self.last_refresh > max_age

    def get_data(self, coin_ids: list[str]) -> dict:
        """Return cached data for the requested coins and keep them polled."""
        now = time.monotonic()
        result = {}
        for coin in coin_ids:
            if coin == "global":
                continue
            self.requested_coins.pop(coin, None)
            self.requested_coins[coin] = now
            result[coin] = self.data.get(coin)
        while len(self.requested_coins) > MAX_TRACKED_COINS:
            del self.requested_coins[next(iter(self.requested_coins))]
        result["global"] = self.data.get("global")
        return result
