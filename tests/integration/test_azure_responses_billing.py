"""Azure serves ``/v1/responses`` on another URL, and the answer is still billed.

Azure has no ``/deployments/{id}/responses`` route: the Responses API lives at
``/openai/v1/responses`` with the deployment name in the body. Billing must
follow the endpoint the client called, not the URL sent upstream.
"""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator, Iterator, MutableMapping
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI, Request
from httpx import AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr.core.db import ApiKey, ReservationRelease
from routstr.payment.models import Architecture, Model, Pricing
from routstr.proxy import refresh_model_maps
from routstr.upstream.azure import AzureUpstreamProvider
from routstr.upstream.base import BaseUpstreamProvider

MODEL = "azure-responses-model"
DEPLOYMENT = "gpt4o-prod"
AZURE_HOST = "example.openai.azure.com"
FIRST_HOST = "first.example.com"
USAGE = {"input_tokens": 1000, "output_tokens": 500, "total_tokens": 1500}
COST_MSATS = 2_000  # 1000 * 0.001 sats + 500 * 0.002 sats
HOLD_MSATS = 50_000
MINT = "http://mint.test"
OUTPUT = [
    {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "hello there"}],
    }
]


def _model(prompt_sats: float, completion_sats: float) -> Model:
    pricing = Pricing(
        prompt=prompt_sats, completion=completion_sats, max_cost=HOLD_MSATS / 1000
    )
    return Model(
        id=MODEL,
        name=MODEL,
        created=1,
        description="test model",
        context_length=8192,
        architecture=Architecture(
            modality="text",
            input_modalities=["text"],
            output_modalities=["text"],
            tokenizer="gpt",
            instruct_type=None,
        ),
        pricing=pricing,
        sats_pricing=pricing,
        canonical_slug=DEPLOYMENT,
    )


class _Azure(AzureUpstreamProvider):
    def get_cached_models(self) -> list[Model]:
        return [_model(0.001, 0.002)]

    async def refresh_models_cache(self) -> None:
        pass


class _CheaperFirst(BaseUpstreamProvider):
    def get_cached_models(self) -> list[Model]:
        return [_model(0.0001, 0.0002)]

    async def refresh_models_cache(self) -> None:
        pass


def _azure() -> _Azure:
    return _Azure(
        base_url=f"https://{AZURE_HOST}",
        api_key="azure-key",
        api_version="2024-02-15-preview",
        provider_fee=1.0,
    )


class FakeAzure:
    """Answers any URL, as the billing must not depend on the route."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.error_status: int | None = None
        self.with_usage = True
        self.hang_mid_stream = False

    async def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == FIRST_HOST:
            return httpx.Response(402, json={"error": {"message": "no credits"}})
        if self.error_status:
            return httpx.Response(
                self.error_status, json={"error": {"message": "boom"}}
            )
        answer = {
            "id": "resp_1",
            "object": "response",
            "model": DEPLOYMENT,
            "status": "completed",
            "output": OUTPUT,
            **({"usage": USAGE} if self.with_usage else {}),
        }
        if not json.loads(request.content).get("stream"):
            return httpx.Response(200, json=answer)
        return httpx.Response(
            200,
            content=self._events(answer),
            headers={"content-type": "text/event-stream"},
        )

    async def _events(self, answer: dict[str, Any]) -> AsyncIterator[bytes]:
        delta = {"type": "response.output_text.delta", "delta": "hello there"}
        yield f"event: {delta['type']}\ndata: {json.dumps(delta)}\n\n".encode()
        if self.hang_mid_stream:
            await asyncio.Event().wait()
        done = {"type": "response.completed", "response": answer}
        yield f"event: {done['type']}\ndata: {json.dumps(done)}\n\n".encode()

    def assert_documented_azure_request(self) -> None:
        sent = self.requests[-1]
        assert str(sent.url) == f"https://{AZURE_HOST}/openai/v1/responses"
        assert sent.headers["api-key"] == "azure-key"
        assert json.loads(sent.content)["model"] == DEPLOYMENT


@pytest.fixture
def azure() -> Iterator[FakeAzure]:
    fake = FakeAzure()
    with (
        patch(
            "httpx.AsyncHTTPTransport.handle_async_request", side_effect=fake.respond
        ),
        patch(
            "routstr.payment.cost_calculation.sats_usd_price",
            return_value=0.0005,
        ),
        patch("routstr.proxy._UPSTREAM_5XX_RETRY_BACKOFF_SECONDS", 0),
    ):
        yield fake


@pytest.fixture
async def providers(
    request: pytest.FixtureRequest, patched_db_engine: None
) -> AsyncGenerator[None, None]:
    """Azure alone, or behind a cheaper provider when parametrized ``True``."""
    installed: list[BaseUpstreamProvider] = [_azure()]
    if getattr(request, "param", False):
        installed.append(_CheaperFirst(f"https://{FIRST_HOST}/v1", "key", 1.0))
    with patch("routstr.proxy._upstreams", installed):
        await refresh_model_maps()
        yield
    await refresh_model_maps()


def _body(stream: bool) -> dict[str, Any]:
    return {"model": MODEL, "input": "hello", "stream": stream}


async def _key(client: AsyncClient, session: AsyncSession) -> ApiKey:
    session.expire_all()
    key_hash = client._test_api_key.removeprefix("sk-")  # type: ignore[attr-defined]
    result = await session.exec(select(ApiKey).where(ApiKey.hashed_key == key_hash))
    return result.one()


async def _charged(client: AsyncClient, session: AsyncSession) -> int:
    """Msats taken from the key, once nothing is held any more."""
    key = await _key(client, session)
    assert key.reserved_balance == 0
    charged = client._test_balance - key.balance  # type: ignore[attr-defined]
    assert charged == key.total_spent
    return charged


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ["/v1/responses", "/responses"])
async def test_bearer_responses_on_azure_are_billed(
    authenticated_client: AsyncClient,
    integration_session: AsyncSession,
    providers: None,
    azure: FakeAzure,
    path: str,
    stream: bool,
) -> None:
    response = await authenticated_client.post(path, json=_body(stream))

    assert response.status_code == 200
    assert "hello there" in response.text
    assert await _charged(authenticated_client, integration_session) == COST_MSATS
    azure.assert_documented_azure_request()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_bearer_responses_without_usage_are_not_free(
    authenticated_client: AsyncClient,
    integration_session: AsyncSession,
    providers: None,
    azure: FakeAzure,
    stream: bool,
) -> None:
    azure.with_usage = False

    response = await authenticated_client.post("/v1/responses", json=_body(stream))

    assert response.status_code == 200
    charged = await _charged(authenticated_client, integration_session)
    assert 0 < charged <= HOLD_MSATS


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("providers", [True], indirect=True)
@pytest.mark.parametrize("stream", [False, True])
async def test_failover_to_azure_bills_responses(
    authenticated_client: AsyncClient,
    integration_session: AsyncSession,
    providers: None,
    azure: FakeAzure,
    stream: bool,
) -> None:
    response = await authenticated_client.post("/v1/responses", json=_body(stream))

    assert response.status_code == 200
    assert [sent.url.host for sent in azure.requests] == [FIRST_HOST, AZURE_HOST]
    assert await _charged(authenticated_client, integration_session) == COST_MSATS
    azure.assert_documented_azure_request()


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_azure_responses_error_is_not_charged(
    authenticated_client: AsyncClient,
    integration_session: AsyncSession,
    providers: None,
    azure: FakeAzure,
    stream: bool,
) -> None:
    azure.error_status = 500

    response = await authenticated_client.post("/v1/responses", json=_body(stream))

    assert response.status_code >= 400
    assert azure.requests
    assert await _charged(authenticated_client, integration_session) == 0


@pytest.mark.integration
@pytest.mark.asyncio
async def test_client_disconnect_mid_stream_is_billed(
    integration_app: FastAPI,
    authenticated_client: AsyncClient,
    integration_session: AsyncSession,
    providers: None,
    azure: FakeAzure,
) -> None:
    """Driven over raw ASGI: httpx's ASGI transport cannot hang up mid stream."""
    azure.hang_mid_stream = True
    first_chunk = asyncio.Event()
    body = json.dumps(_body(True)).encode()
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        if messages:
            return messages.pop()
        await first_chunk.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if b"hello there" in message.get("body", b""):
            first_chunk.set()

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/responses",
        "raw_path": b"/v1/responses",
        "query_string": b"",
        "headers": [
            (b"authorization", authenticated_client.headers["authorization"].encode()),
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ],
        "client": ("127.0.0.1", 1),
        "server": ("test", 80),
    }
    await asyncio.wait_for(integration_app(scope, receive, send), 20)  # type: ignore[arg-type]

    assert first_chunk.is_set()
    for _ in range(100):
        key = await _key(authenticated_client, integration_session)
        if key.reserved_balance == 0:
            break
        await asyncio.sleep(0.05)
    charged = await _charged(authenticated_client, integration_session)
    assert 0 < charged <= HOLD_MSATS
    records = (await integration_session.exec(select(ReservationRelease))).all()
    assert [record.status for record in records] == ["charged"]


async def _still_connected() -> dict[str, Any]:
    """An ASGI receive for a client that never hangs up."""
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


async def _discard(message: MutableMapping[str, Any]) -> None:
    pass


async def _pay_with_x_cashu(stream: bool, refunds: list[int]) -> int:
    """Pay 50 sats for one request; append the refunds and return the status."""

    async def send_token(
        amount: int, unit: str = "sat", mint_url: str | None = None
    ) -> str:
        refunds.append(amount)
        return f"cashuBrefund{amount}"

    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/v1/responses",
            "headers": [],
            "query_string": b"",
        }
    )
    request.state.request_id = "req-azure"
    with (
        patch("routstr.upstream.base.send_token", send_token),
        patch("routstr.payment.x_cashu_settlement.send_token", send_token),
        patch("routstr.upstream.base.token_mint_url", lambda _t, m=None: m or MINT),
        patch("routstr.payment.x_cashu_settlement.token_mint_url", lambda _t, m: m),
        patch(
            "routstr.upstream.base.recieve_token",
            AsyncMock(return_value=(HOLD_MSATS // 1000, "sat", MINT)),
        ),
    ):
        response = await _azure().handle_x_cashu_responses(
            request,
            "cashuApayment",
            "v1/responses",
            HOLD_MSATS,
            _model(0.001, 0.002),
            request_body=json.dumps(_body(stream)).encode(),
        )
        await response(request.scope, _still_connected, _discard)
    return response.status_code


@pytest.mark.integration
@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_x_cashu_responses_on_azure_refund_the_change(
    patched_db_engine: None, azure: FakeAzure, stream: bool
) -> None:
    refunds: list[int] = []

    assert await _pay_with_x_cashu(stream, refunds) == 200

    assert refunds == [(HOLD_MSATS - COST_MSATS) // 1000]
    azure.assert_documented_azure_request()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_x_cashu_azure_error_refunds_everything(
    patched_db_engine: None, azure: FakeAzure
) -> None:
    azure.error_status = 500
    refunds: list[int] = []

    assert await _pay_with_x_cashu(False, refunds) >= 400

    assert refunds == [HOLD_MSATS // 1000]
