"""``POST /v1/balance/topup/status``: what the ledger may and may not claim.

The endpoint exists so a client that lost the response to a deposit can ask
the node rather than guess from the mint. Its whole value is in being
conservative, so most of these tests assert what it refuses to say.
"""

from __future__ import annotations

import hashlib
from collections.abc import AsyncIterator
from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr import balance as balance_module
from routstr.core import db
from routstr.topup_status import deposit_row_id, normalize_token

TOKEN = "cashu" + "A" * 40
OTHER_TOKEN = "cashu" + "B" * 40
KEY_HASH = "a" * 64
OTHER_KEY_HASH = "b" * 64


@pytest.fixture
async def session(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncSession]:
    """A standalone database the status lookups read through ``create_session``."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'topup.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(SQLModel.metadata.create_all)

    class _SessionFactory:  # stand-in for the module-level context manager
        def __call__(self) -> AsyncSession:
            return AsyncSession(engine, expire_on_commit=False)

    monkeypatch.setattr(db, "create_session", _SessionFactory())
    async with AsyncSession(engine, expire_on_commit=False) as active:
        yield active
    await engine.dispose()


@pytest.fixture
async def client(session: AsyncSession) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.include_router(balance_module.balance_router)
    app.include_router(balance_module.deprecated_wallet_router)

    async def override_get_session() -> AsyncIterator[AsyncSession]:
        yield session

    from routstr.core.db import get_session

    app.dependency_overrides[get_session] = override_get_session
    async with AsyncClient(
        transport=ASGITransport(app=app),  # type: ignore[arg-type]
        base_url="http://test",
    ) as http:
        yield http


async def _credit(
    session: AsyncSession,
    *,
    token: str = TOKEN,
    key_hash: str = KEY_HASH,
    amount: int = 5_000,
    unit: str = "sat",
    row_id: str | None = None,
) -> db.CashuTransaction:
    row = db.CashuTransaction(
        id=row_id or deposit_row_id(normalize_token(token)),
        token=token,
        amount=amount,
        unit=unit,
        type="in",
        source="apikey",
        api_key_hashed_key=key_hash,
    )
    session.add(row)
    await session.commit()
    return row


async def _swap(
    session: AsyncSession,
    *,
    token: str = TOKEN,
    key_hash: str = KEY_HASH,
    status: str = "melting",
    change_token: str | None = None,
    token_hash: str | None = "set",
) -> db.CashuSwap:
    row = db.CashuSwap(
        direction="in",
        status=status,
        api_key_hashed_key=key_hash,
        token_hash=(
            hashlib.sha256(normalize_token(token).encode()).hexdigest()
            if token_hash == "set"
            else token_hash
        ),
        token=normalize_token(token),
        source_mint="https://foreign.example",
        source_unit="sat",
        source_amount=5_000,
        destination_mint="https://trusted.example",
        destination_unit="msat",
        destination_amount=4_900_000,
        change_token=change_token,
    )
    session.add(row)
    await session.commit()
    return row


async def _status(client: AsyncClient, token: str, key_hash: str = KEY_HASH) -> Any:
    response = await client.post(
        "/v1/balance/topup/status",
        json={"cashu_token": token},
        headers={"Authorization": f"Bearer sk-{key_hash}"},
    )
    assert response.status_code == 200, response.text
    return response.json()


# --- positive evidence -------------------------------------------------------


@pytest.mark.asyncio
async def test_credited_reports_the_deposit_and_its_key(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _credit(session)

    row = await session.get(db.CashuTransaction, deposit_row_id(TOKEN))
    assert row is not None
    assert await _status(client, TOKEN) == {
        "status": "credited",
        "api_key": "sk-" + KEY_HASH,
        "credited_msats": 5_000_000,
        "credited_at": row.created_at,
    }


@pytest.mark.asyncio
async def test_credited_converts_a_msat_row(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _credit(session, amount=1_500_000, unit="msat")

    assert (await _status(client, TOKEN))["credited_msats"] == 1_500_000


@pytest.mark.asyncio
async def test_whitespace_in_the_replayed_token_still_matches(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The POST strips newlines before storing, so a replay with them must too."""
    await _credit(session)

    assert (await _status(client, TOKEN[:20] + "\n\t" + TOKEN[20:]))[
        "status"
    ] == "credited"


@pytest.mark.asyncio
async def test_a_row_written_with_a_random_id_is_not_found(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Pre-change rows answer not_seen: finding them would scan the ledger."""
    await _credit(session, row_id="legacy-random-id")

    assert (await _status(client, TOKEN))["status"] == "not_seen"


@pytest.mark.asyncio
async def test_an_oversized_token_is_rejected_before_any_lookup(
    client: AsyncClient,
) -> None:
    response = await client.post(
        "/v1/balance/topup/status",
        json={"cashu_token": "x" * (64 * 1024 + 1)},
        headers={"Authorization": "Bearer sk-" + KEY_HASH},
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_the_cashu_credential_that_made_the_deposit_answers_for_it(
    client: AsyncClient, session: AsyncSession
) -> None:
    """A first-use depositing token is the key its own deposit created."""
    cashu_bearer = "cashu" + "C" * 40
    await _credit(
        session,
        token=cashu_bearer,
        key_hash=hashlib.sha256(cashu_bearer.encode()).hexdigest(),
    )

    response = await client.post(
        "/v1/balance/topup/status",
        json={"cashu_token": cashu_bearer},
        headers={"Authorization": f"Bearer {cashu_bearer}"},
    )

    assert response.json()["status"] == "credited"


# --- what it must refuse to claim -------------------------------------------


@pytest.mark.asyncio
async def test_a_deposit_credited_to_another_key_is_invisible(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Answering otherwise would make this an oracle for other keys' deposits."""
    await _credit(session, key_hash=OTHER_KEY_HASH)

    assert (await _status(client, TOKEN, KEY_HASH))["status"] == "not_seen"


@pytest.mark.asyncio
async def test_a_miss_is_not_seen_and_claims_nothing_else(
    client: AsyncClient, session: AsyncSession
) -> None:
    assert await _status(client, OTHER_TOKEN) == {"status": "not_seen"}


@pytest.mark.asyncio
async def test_an_x_cashu_payment_row_is_not_a_deposit(
    client: AsyncClient, session: AsyncSession
) -> None:
    """X-Cashu payments settle on their own lifecycle and credit no key here."""
    session.add(
        db.CashuTransaction(
            token=TOKEN,
            amount=5_000,
            unit="sat",
            type="in",
            source="x-cashu",
        )
    )
    await session.commit()

    assert (await _status(client, TOKEN))["status"] == "not_seen"


@pytest.mark.asyncio
@pytest.mark.parametrize("swap_status", ["melting", "melted", "minted", "issued"])
async def test_a_swap_without_a_receipt_is_pending(
    client: AsyncClient, session: AsyncSession, swap_status: str
) -> None:
    await _swap(session, status=swap_status)

    assert await _status(client, TOKEN) == {"status": "pending"}


@pytest.mark.asyncio
async def test_an_ambiguous_swap_stays_ambiguous(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _swap(session, status="ambiguous")

    assert (await _status(client, TOKEN))["status"] == "ambiguous"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [None, "cashuAchange"])
async def test_a_failed_swap_is_never_a_licence_to_retry(
    client: AsyncClient, session: AsyncSession, change: str | None
) -> None:
    """The journal says ``failed`` for already-spent tokens too, and for a swap
    whose funds were minted but whose key vanished. A name is not a receipt."""
    await _swap(session, status="failed", change_token=change)

    assert (await _status(client, TOKEN))["status"] == "ambiguous"


@pytest.mark.asyncio
async def test_a_credited_swap_without_its_ledger_row_is_ambiguous(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The credit row is the evidence; a status name that disagrees is a bug."""
    await _swap(session, status="credited")

    assert (await _status(client, TOKEN))["status"] == "ambiguous"


@pytest.mark.asyncio
async def test_a_swap_from_another_key_is_invisible(
    client: AsyncClient, session: AsyncSession
) -> None:
    await _swap(session, status="melted", key_hash=OTHER_KEY_HASH)

    assert (await _status(client, TOKEN))["status"] == "not_seen"


@pytest.mark.asyncio
async def test_a_swap_that_dropped_its_token_hash_is_not_seen(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Clean refusals clear ``token_hash``; those deposits never touched money."""
    await _swap(session, status="failed", token_hash=None)

    assert (await _status(client, TOKEN))["status"] == "not_seen"


# --- read-only + auth -------------------------------------------------------


@pytest.mark.asyncio
async def test_the_status_endpoint_writes_nothing(
    client: AsyncClient, session: AsyncSession
) -> None:
    from sqlmodel import col, func

    await _credit(session)
    before = (await session.exec(select(func.count(col(db.CashuTransaction.id))))).one()

    await _status(client, TOKEN)

    after = (await session.exec(select(func.count(col(db.CashuTransaction.id))))).one()
    assert before == after


@pytest.mark.asyncio
async def test_the_status_endpoint_never_redeems_a_first_use_cashu_credential(
    client: AsyncClient, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``get_key_from_header`` would redeem it, moving money for a read."""
    from routstr import auth

    redeem = pytest.fail
    monkeypatch.setattr(auth, "validate_bearer_key", redeem)
    monkeypatch.setattr(auth, "credit_balance", redeem, raising=False)

    response = await client.post(
        "/v1/balance/topup/status",
        json={"cashu_token": TOKEN},
        headers={"Authorization": "Bearer cashuAunredeemed"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "not_seen"


@pytest.mark.asyncio
async def test_a_missing_credential_is_refused(client: AsyncClient) -> None:
    response = await client.post(
        "/v1/balance/topup/status", json={"cashu_token": TOKEN}
    )

    assert response.status_code == 401


@pytest.mark.asyncio
async def test_the_status_route_is_reachable_on_the_deprecated_wallet_prefix(
    client: AsyncClient, session: AsyncSession
) -> None:
    """Deployed SDKs call ``/v1/wallet/topup``; the status must sit beside it."""
    await _credit(session)

    response = await client.post(
        "/v1/wallet/topup/status",
        json={"cashu_token": TOKEN},
        headers={"Authorization": f"Bearer sk-{KEY_HASH}"},
    )

    assert response.json()["status"] == "credited"


@pytest.mark.asyncio
async def test_a_deposit_does_not_collide_with_an_x_cashu_row_for_the_same_token(
    client: AsyncClient, session: AsyncSession
) -> None:
    """The two journals share a table; their row ids must not share a space."""
    x_cashu_id = hashlib.sha256(f"in\0{TOKEN}".encode()).hexdigest()
    session.add(
        db.CashuTransaction(
            id=x_cashu_id,
            token=TOKEN,
            amount=5_000,
            unit="sat",
            type="in",
            source="x-cashu",
        )
    )
    await session.commit()

    # A deposit of the same token must be insertable, not a duplicate-id error.
    await _credit(session)

    rows = (await session.exec(select(db.CashuTransaction))).all()
    assert sorted(row.source for row in rows) == ["apikey", "x-cashu"]
    assert (await _status(client, TOKEN))["status"] == "credited"
