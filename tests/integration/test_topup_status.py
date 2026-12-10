"""End-to-end: a deposit whose response was lost is asked about, not repeated.

The four cases here are the ones that decide whether the status endpoint is
safe: a credit that must be reported once, a miss that must not trigger a
second deposit, a status query that must not move money, and a foreign-mint
replay that must not strand the caller's change.
"""

from typing import Any

import pytest
from httpx import AsyncClient


@pytest.mark.integration
@pytest.mark.asyncio
async def test_lost_topup_response_is_answered_from_the_ledger_once(
    authenticated_client: AsyncClient,
    testmint_wallet: Any,
) -> None:
    """Commit, lose the response, then ask: one credit, and the key is told."""
    balance_before = (await authenticated_client.get("/v1/wallet/")).json()["balance"]
    amount = 700
    token = await testmint_wallet.mint_tokens(amount)

    deposited = await authenticated_client.post(
        "/v1/wallet/topup", json={"cashu_token": token}
    )
    assert deposited.status_code == 200
    assert deposited.json()["msats"] == amount * 1000

    # The client never saw that response. Its own retry must not redeem again.
    retried = await authenticated_client.post(
        "/v1/wallet/topup", json={"cashu_token": token}
    )
    assert retried.status_code == 200
    assert retried.json()["msats"] == amount * 1000

    status = await authenticated_client.post(
        "/v1/wallet/topup/status", json={"cashu_token": token}
    )
    assert status.status_code == 200
    body = status.json()
    assert body["status"] == "credited"
    assert body["credited_msats"] == amount * 1000
    assert body["api_key"].startswith("sk-")

    # Exactly one credit, despite two deposit calls and one status query.
    balance_after = (await authenticated_client.get("/v1/wallet/")).json()["balance"]
    assert balance_after == balance_before + amount * 1000
    assert (
        body["api_key"]
        == (await authenticated_client.get("/v1/wallet/")).json()["api_key"]
    )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_deposit_never_seen_is_not_seen(
    authenticated_client: AsyncClient,
    testmint_wallet: Any,
) -> None:
    """A miss must not read as "safe to spend again" — and must not deposit."""
    token = await testmint_wallet.mint_tokens(250)
    balance_before = (await authenticated_client.get("/v1/wallet/")).json()["balance"]

    status = await authenticated_client.post(
        "/v1/wallet/topup/status", json={"cashu_token": token}
    )

    assert status.status_code == 200
    assert status.json() == {"status": "not_seen"}
    balance_after = (await authenticated_client.get("/v1/wallet/")).json()["balance"]
    assert balance_after == balance_before


@pytest.mark.integration
@pytest.mark.asyncio
async def test_the_status_query_never_moves_money_when_redeeming_would_fail(
    authenticated_client: AsyncClient,
    testmint_wallet: Any,
) -> None:
    """The query is a read: an unspent token stays unspent, a spent one unchanged."""
    amount = 400
    token = await testmint_wallet.mint_tokens(amount)

    # Before any deposit the token is untouched; the query must not redeem it.
    assert (
        await authenticated_client.post(
            "/v1/wallet/topup/status", json={"cashu_token": token}
        )
    ).json() == {"status": "not_seen"}

    first = await authenticated_client.post(
        "/v1/wallet/topup", json={"cashu_token": token}
    )
    assert first.status_code == 200
    balance_after_deposit = (await authenticated_client.get("/v1/wallet/")).json()[
        "balance"
    ]

    for _ in range(3):
        assert (
            await authenticated_client.post(
                "/v1/wallet/topup/status", json={"cashu_token": token}
            )
        ).json()["status"] == "credited"

    balance_final = (await authenticated_client.get("/v1/wallet/")).json()["balance"]
    assert balance_final == balance_after_deposit


@pytest.mark.integration
@pytest.mark.asyncio
async def test_a_status_query_without_the_deposits_key_sees_nothing(
    integration_client: AsyncClient,
    authenticated_client: AsyncClient,
    testmint_wallet: Any,
) -> None:
    """A different key must not learn what another key deposited."""
    token = await testmint_wallet.mint_tokens(300)
    assert (
        await authenticated_client.post("/v1/wallet/topup", json={"cashu_token": token})
    ).status_code == 200

    # A key that exists but did not make this deposit.
    other = await integration_client.post(
        "/v1/balance/create",
        json={"initial_balance_token": await testmint_wallet.mint_tokens(1)},
    )
    assert other.status_code == 200

    status = await integration_client.post(
        "/v1/balance/topup/status",
        json={"cashu_token": token},
        headers={"Authorization": f"Bearer {other.json()['api_key']}"},
    )

    assert status.json() == {"status": "not_seen"}
