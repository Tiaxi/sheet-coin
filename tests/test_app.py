import gzip
import logging

import httpx
import pytest
import respx
import uvicorn
from fastapi.testclient import TestClient

from sheet_coin import app as app_module
from sheet_coin.app import create_app
from sheet_coin.collector import CryptoDataCollector
from sheet_coin.config import Settings


def make_client():
    settings = Settings(auth_username="testuser", auth_password="testpass")
    collector = CryptoDataCollector()
    app = create_app(settings=settings, collector=collector)
    return TestClient(app), collector


def test_rejects_missing_credentials():
    client, _ = make_client()
    resp = client.post("/coins", json=["bitcoin"])
    assert resp.status_code == 401


def test_rejects_wrong_credentials():
    client, _ = make_client()
    resp = client.post("/coins", json=["bitcoin"], auth=("wrong", "creds"))
    assert resp.status_code == 401


def test_accepts_correct_credentials():
    client, _ = make_client()
    resp = client.post("/coins", json=["bitcoin"], auth=("testuser", "testpass"))
    assert resp.status_code == 200


def test_data_endpoint_returns_cached_data():
    client, collector = make_client()
    collector.data = {
        "bitcoin": {"price": 50000},
        "global": {"market_cap": 1e12},
    }
    resp = client.post("/coins", json=["bitcoin"], auth=("testuser", "testpass"))
    assert resp.status_code == 200
    data = resp.json()
    assert data["bitcoin"] == {"price": 50000}
    assert data["global"] == {"market_cap": 1e12}


def test_data_endpoint_returns_none_for_uncached():
    client, _ = make_client()
    resp = client.post("/coins", json=["bitcoin"], auth=("testuser", "testpass"))
    assert resp.status_code == 200
    data = resp.json()
    assert data["bitcoin"] is None
    assert data["global"] is None


def test_coins_endpoint_rejects_non_list_body():
    client, collector = make_client()
    resp = client.post(
        "/coins", json={"coins": ["bitcoin"]}, auth=("testuser", "testpass")
    )
    assert resp.status_code == 422
    assert collector.requested_coins == {}


def test_coins_endpoint_accepts_json_without_json_content_type():
    client, _ = make_client()
    resp = client.post(
        "/coins",
        content='["bitcoin"]',
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        auth=("testuser", "testpass"),
    )
    assert resp.status_code == 200
    assert resp.json() == {"bitcoin": None, "global": None}


def test_health_reports_ok_while_data_is_fresh():
    client, _ = make_client()
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_health_reports_stale_data():
    client, collector = make_client()
    collector.last_refresh -= 10_000
    resp = client.get("/health")
    assert resp.status_code == 503
    assert resp.json() == {"status": "stale"}


PUBLIC_ADDRESS = "93.184.215.14"
AUTH = ("testuser", "testpass")


@pytest.fixture
def public_dns(monkeypatch):
    async def resolve(_host, _port):
        return [PUBLIC_ADDRESS]

    monkeypatch.setattr(app_module, "resolve_public_addresses", resolve)


def proxy(client, url):
    return client.post("/proxy", json={"url": url}, auth=AUTH)


@pytest.mark.usefixtures("public_dns")
def test_proxy_endpoint_forwards_request():
    client, _ = make_client()
    with respx.mock:
        route = respx.get(f"https://{PUBLIC_ADDRESS}/test").respond(
            json={"result": "ok"}
        )
        resp = proxy(client, "https://api.example.com/test")
    assert resp.status_code == 200
    assert resp.json() == {"result": "ok"}
    request = route.calls.last.request
    assert request.headers["host"] == "api.example.com"
    assert request.extensions["sni_hostname"] == "api.example.com"


def test_proxy_endpoint_tries_next_address_after_connect_error(monkeypatch):
    async def resolve(_host, _port):
        return ["203.0.113.10", PUBLIC_ADDRESS]

    monkeypatch.setattr(app_module, "resolve_public_addresses", resolve)
    client, _ = make_client()
    with respx.mock:
        respx.get("https://203.0.113.10/test").mock(
            side_effect=httpx.ConnectError("unreachable")
        )
        respx.get(f"https://{PUBLIC_ADDRESS}/test").respond(json={"ok": True})
        resp = proxy(client, "https://api.example.com/test")
    assert resp.status_code == 200
    assert resp.json() == {"ok": True}


def test_proxy_endpoint_accepts_json_without_json_content_type():
    client, _ = make_client()
    resp = client.post(
        "/proxy",
        content="{}",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        auth=AUTH,
    )
    assert resp.status_code == 204


def test_proxy_endpoint_returns_204_when_no_url():
    client, _ = make_client()
    resp = client.post("/proxy", json={}, auth=AUTH)
    assert resp.status_code == 204


def test_proxy_endpoint_rejects_non_object_body():
    client, _ = make_client()
    resp = client.post("/proxy", json=["https://api.example.com"], auth=AUTH)
    assert resp.status_code == 422


def test_proxy_endpoint_rejects_invalid_scheme():
    client, _ = make_client()
    resp = proxy(client, "file:///etc/passwd")
    assert resp.status_code == 400


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/admin",
        "http://localhost/",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "http://[::ffff:192.168.1.1]/",
    ],
)
def test_proxy_endpoint_rejects_non_public_destinations(url):
    client, _ = make_client()
    with respx.mock:
        resp = proxy(client, url)
    assert resp.status_code == 403


async def test_resolve_public_address_rejects_mixed_results(monkeypatch):
    async def getaddrinfo(*_args, **_kwargs):
        return [
            (None, None, None, "", ("93.184.215.14", 443)),
            (None, None, None, "", ("10.0.0.5", 443)),
        ]

    loop = app_module.asyncio.get_running_loop()
    monkeypatch.setattr(loop, "getaddrinfo", getaddrinfo)
    with pytest.raises(app_module.HTTPException) as exc:
        await app_module.resolve_public_addresses("mixed.example", 443)
    assert exc.value.status_code == 403


@pytest.mark.usefixtures("public_dns")
def test_proxy_endpoint_returns_502_on_upstream_error():
    client, _ = make_client()
    with respx.mock:
        respx.get(f"https://{PUBLIC_ADDRESS}/fail").respond(status_code=500)
        resp = proxy(client, "https://api.example.com/fail")
    assert resp.status_code == 502


@pytest.mark.usefixtures("public_dns")
def test_proxy_endpoint_returns_502_on_non_json_response():
    client, _ = make_client()
    with respx.mock:
        respx.get(f"https://{PUBLIC_ADDRESS}/html").respond(html="<html></html>")
        resp = proxy(client, "https://api.example.com/html")
    assert resp.status_code == 502


@pytest.mark.usefixtures("public_dns")
@pytest.mark.parametrize("content", [b'{"x": NaN}', b'{"x": 1e400}'])
def test_proxy_endpoint_returns_502_on_non_finite_number(content):
    client, _ = make_client()
    with respx.mock:
        respx.get(f"https://{PUBLIC_ADDRESS}/nan").respond(content=content)
        resp = proxy(client, "https://api.example.com/nan")
    assert resp.status_code == 502


@pytest.mark.usefixtures("public_dns")
def test_proxy_endpoint_returns_502_on_compressed_response():
    client, _ = make_client()
    with respx.mock:
        respx.get(f"https://{PUBLIC_ADDRESS}/gz").respond(
            content=gzip.compress(b"{}"), headers={"Content-Encoding": "gzip"}
        )
        resp = proxy(client, "https://api.example.com/gz")
    assert resp.status_code == 502


@pytest.mark.usefixtures("public_dns")
def test_proxy_endpoint_requests_uncompressed_body():
    client, _ = make_client()
    with respx.mock:
        route = respx.get(f"https://{PUBLIC_ADDRESS}/test").respond(json={})
        proxy(client, "https://api.example.com/test")
    assert route.calls.last.request.headers["accept-encoding"] == "identity"


@pytest.mark.usefixtures("public_dns")
def test_proxy_endpoint_returns_502_on_oversized_response():
    client, _ = make_client()
    oversized = b"[" + b"0," * app_module.MAX_PROXY_RESPONSE_BYTES + b"0]"
    with respx.mock:
        respx.get(f"https://{PUBLIC_ADDRESS}/big").respond(content=oversized)
        resp = proxy(client, "https://api.example.com/big")
    assert resp.status_code == 502


@pytest.mark.usefixtures("public_dns")
def test_proxy_endpoint_logs_destination_without_query(caplog):
    client, _ = make_client()
    caplog.set_level(logging.INFO, logger="sheet_coin.app")
    caplog.set_level(logging.WARNING, logger="httpx")
    with respx.mock:
        respx.get(f"https://{PUBLIC_ADDRESS}/data").respond(status_code=500)
        proxy(client, "https://api.example.com/data?api_key=synthetic-secret")
    assert "api.example.com" in caplog.text
    assert "synthetic-secret" not in caplog.text


def test_main_keeps_httpx_request_urls_out_of_info_logs(monkeypatch):
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        app_module,
        "get_settings",
        lambda: Settings(auth_username="u", auth_password="p", _env_file=None),
    )
    httpx_logger = logging.getLogger("httpx")
    monkeypatch.setattr(httpx_logger, "level", logging.NOTSET)
    monkeypatch.setattr(logging.getLogger(), "level", logging.INFO)
    app_module.main()
    assert httpx_logger.getEffectiveLevel() > logging.INFO
