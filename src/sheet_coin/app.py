"""FastAPI application exposing CoinGecko data to Google Sheets."""

import asyncio
import contextlib
import ipaddress
import json
import logging
import secrets
import socket
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Annotated

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, TypeAdapter, ValidationError

from .collector import CryptoDataCollector
from .config import Settings, get_settings

logger = logging.getLogger(__name__)
security = HTTPBasic()
router = APIRouter()
coin_ids_adapter = TypeAdapter(list[str])

MAX_PROXY_RESPONSE_BYTES = 5 * 1024 * 1024


class ProxyRequest(BaseModel):
    """Body of a /proxy request."""

    url: str | None = None


def verify_credentials(
    credentials: Annotated[HTTPBasicCredentials, Depends(security)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    """Raise 401 if Basic Auth credentials don't match settings."""
    if not (
        secrets.compare_digest(credentials.username, settings.auth_username)
        and secrets.compare_digest(credentials.password, settings.auth_password)
    ):
        raise HTTPException(status_code=401, detail="Unauthorized")


def get_collector(request: Request) -> CryptoDataCollector:
    """Extract the collector from application state."""
    return request.app.state.collector


@router.get("/health", response_model=None)
async def health(
    collector: Annotated[CryptoDataCollector, Depends(get_collector)],
) -> dict[str, str] | JSONResponse:
    """Report unhealthy when cached market data has stopped refreshing."""
    if collector.is_stale():
        return JSONResponse(status_code=503, content={"status": "stale"})
    return {"status": "ok"}


@router.post("/coins", dependencies=[Depends(verify_credentials)])
async def get_coin_data(
    request: Request,
    collector: Annotated[CryptoDataCollector, Depends(get_collector)],
) -> dict:
    """Return cached coin data for the requested IDs."""
    try:
        coin_ids = coin_ids_adapter.validate_json(await request.body())
    except ValidationError as err:
        raise HTTPException(
            status_code=422, detail="Body must be a JSON array of coin IDs"
        ) from err
    return collector.get_data(coin_ids)


async def resolve_public_addresses(host: str, port: int) -> list[str]:
    """Resolve host and return its addresses, refusing non-public destinations."""
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except OSError as err:
        raise HTTPException(status_code=502, detail="Upstream request failed") from err
    addresses = [ipaddress.ip_address(info[4][0]) for info in infos]
    if not addresses or not all(address.is_global for address in addresses):
        raise HTTPException(status_code=403, detail="Destination is not allowed")
    return list(dict.fromkeys(str(address) for address in addresses))


async def fetch_json(url: httpx.URL, address: str) -> JSONResponse:
    """GET url from the pinned address and return its bounded JSON body."""
    host = url.raw_host.decode("ascii")
    extensions = {"sni_hostname": host} if url.scheme == "https" else {}
    async with (
        httpx.AsyncClient(trust_env=False) as client,
        client.stream(
            "GET",
            url.copy_with(host=address),
            headers={
                "Host": url.netloc.decode("ascii"),
                "Accept-Encoding": "identity",
            },
            extensions=extensions,
        ) as resp,
    ):
        resp.raise_for_status()
        # Read raw bytes so the size cap holds; a compressed body could expand.
        if resp.headers.get("Content-Encoding", "identity").lower() != "identity":
            msg = "Upstream response is compressed"
            raise ValueError(msg)
        body = bytearray()
        async for chunk in resp.aiter_raw():
            body += chunk
            if len(body) > MAX_PROXY_RESPONSE_BYTES:
                msg = "Upstream response is too large"
                raise ValueError(msg)
    # Rendering here rejects NaN and Infinity, which JSON responses cannot encode.
    return JSONResponse(json.loads(body))


@router.post("/proxy", dependencies=[Depends(verify_credentials)], response_model=None)
async def proxy_request(request: Request) -> Response:
    """Forward a GET request to a public URL and return the JSON response."""
    try:
        body = ProxyRequest.model_validate_json(await request.body())
    except ValidationError as err:
        raise HTTPException(
            status_code=422, detail='Body must be a JSON object like {"url": ...}'
        ) from err
    if body.url is None:
        return Response(status_code=204)
    try:
        url = httpx.URL(body.url)
    except httpx.InvalidURL as err:
        raise HTTPException(status_code=400, detail="Invalid URL") from err
    if url.scheme not in ("https", "http") or not url.host:
        raise HTTPException(status_code=400, detail="Only HTTP(S) URLs are allowed")
    destination = f"{url.scheme}://{url.host}"
    logger.info("Proxy request to %s", destination)
    addresses = await resolve_public_addresses(
        url.raw_host.decode("ascii"), url.port or (443 if url.scheme == "https" else 80)
    )
    try:
        for address in addresses[:-1]:
            with contextlib.suppress(httpx.ConnectError, httpx.ConnectTimeout):
                return await fetch_json(url, address)
        return await fetch_json(url, addresses[-1])
    except (httpx.HTTPError, ValueError) as err:
        logger.warning(
            "Proxy request to %s failed: %s", destination, type(err).__name__
        )
        raise HTTPException(status_code=502, detail="Upstream request failed") from err


def create_app(
    settings: Settings | None = None,
    collector: CryptoDataCollector | None = None,
) -> FastAPI:
    """Build and return the FastAPI application."""
    _settings = settings or get_settings()
    _managed = collector is None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        c = collector or CryptoDataCollector(
            timeout=_settings.api_timeout,
            polling_interval=_settings.polling_interval,
        )
        _app.state.collector = c
        if _managed:
            await c.start()
        yield
        if _managed:
            await c.stop()

    application = FastAPI(lifespan=lifespan)
    application.dependency_overrides[get_settings] = lambda: _settings
    if collector is not None:
        application.dependency_overrides[get_collector] = lambda: collector
    application.include_router(router)
    return application


def main() -> None:
    """Run the application with uvicorn."""
    import uvicorn  # noqa: PLC0415

    settings = get_settings()
    logging.basicConfig(
        level=settings.log_level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    # httpx logs full request URLs at INFO, including /proxy query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    uvicorn.run(
        "sheet_coin.app:create_app",
        host="0.0.0.0",  # noqa: S104
        port=settings.port,
        factory=True,
    )
