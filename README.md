# sheet-coin

A lightweight self-hosted proxy between the [CoinGecko API](https://www.coingecko.com/en/api) and Google Sheets. Google Apps Script polling CoinGecko directly gets heavily rate-limited due to shared Google IPs — this proxy runs on your own server, fetches coin data on a background loop, and serves cached results to your spreadsheet on demand.

Built with Python 3.14, FastAPI, httpx, and uv.

## How It Works

1. The proxy polls CoinGecko every 45 seconds (configurable) and caches coin + global market data in memory.
2. Your Google Apps Script sends a POST with a list of coin IDs and gets back the cached data instantly.
3. A generic proxy endpoint lets the script fetch any public HTTP(S) JSON URL through your server if needed.

Both endpoints are protected with HTTP Basic authentication.

## Quick Start

```bash
cp .env.example .env   # edit with your credentials
```

### Docker Compose (recommended)

```bash
docker compose up -d
```

The service speaks plain HTTP, and clients send Basic Auth credentials with every request to `/coins` and `/proxy`, so run it behind a reverse proxy that terminates HTTPS, such as Caddy:

```
sheet-coin.example.com {
    reverse_proxy 127.0.0.1:19877
}
```

Compose publishes the port on `127.0.0.1` by default, so only a proxy on the same host can reach it. This needs Docker Engine 28.0.0 or later; older versions let hosts on the same local network reach loopback-published ports. If your proxy runs elsewhere, set `SHEET_COIN_BIND_ADDRESS` and keep the port closed to the internet; Docker's published ports bypass host firewalls such as `ufw`.

### Local

```bash
uv sync
uv run sheet-coin
```

## Configuration

All settings are loaded from environment variables (prefix `SHEET_COIN_`) or a `.env` file.

| Variable | Required | Default | Description |
|---|---|---|---|
| `SHEET_COIN_AUTH_USERNAME` | Yes | — | HTTP Basic auth username |
| `SHEET_COIN_AUTH_PASSWORD` | Yes | — | HTTP Basic auth password |
| `SHEET_COIN_PORT` | No | `19877` | Server port |
| `SHEET_COIN_POLLING_INTERVAL` | No | `45` | Seconds between CoinGecko polls |
| `SHEET_COIN_API_TIMEOUT` | No | `60` | HTTP timeout for API calls |
| `SHEET_COIN_LOG_LEVEL` | No | `INFO` | Logging level |
| `SHEET_COIN_BIND_ADDRESS` | No | `127.0.0.1` | Host address Docker Compose publishes the port on |
| `TZ` | No | `UTC` | Timezone for log timestamps in Docker |

## API

### `POST /coins`

Returns cached coin data. Send a JSON array of [CoinGecko coin IDs](https://docs.coingecko.com/reference/coins-list):

```bash
curl -u user:pass -X POST -H 'Content-Type: application/json' \
  -d '["bitcoin", "ethereum"]' \
  http://localhost:19877/coins
```

Response includes data for each requested coin plus a `global` key with market-wide data. The first request for a given coin returns `null` until the next polling cycle fetches it.

Each requested coin stays in the polling schedule for an hour after its last request, up to 100 coins; the least recently requested coins are dropped first.

### `GET /health`

Returns `200 {"status": "ok"}`, or `503 {"status": "stale"}` when global market data has not refreshed for five polling intervals plus the API timeout.

### `POST /proxy`

Proxies a GET request to a public HTTP(S) URL and returns its JSON body:

```bash
curl -u user:pass -X POST -H 'Content-Type: application/json' \
  -d '{"url": "https://api.coingecko.com/api/v3/ping"}' \
  http://localhost:19877/proxy
```

Destinations that resolve to private, loopback, link-local, or other non-public addresses are refused with `403`. Redirects are not followed. Upstream errors, non-JSON bodies, and bodies over 5 MB return `502`. Logs record only the destination's scheme and host.

## Development

```bash
uv sync
uv run pytest -v
```

Requires Python >= 3.14.
