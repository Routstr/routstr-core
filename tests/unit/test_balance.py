import json
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

from routstr.balance import refund_wallet_endpoint, topup_wallet_endpoint
from routstr.core.db import ApiKey, CashuTransaction
from routstr.wallet import MintConnectionError, credit_balance


def _make_cashu_tx(
    token: str,
    amount: int,
    unit: str,
    type: str = "out",
    request_id: str | None = "req-abc",
    swept: bool = False,
    collected: bool = False,
) -> CashuTransaction:
    tx = CashuTransaction(
        token=token, amount=amount, unit=unit, type=type, request_id=request_id
    )
    tx.swept = swept
    tx.collected = collected
    return tx


def _exec_result(tx: CashuTransaction | None) -> MagicMock:
    result = MagicMock()
    result.first.return_value = tx
    return result


def _update_result(rowcount: int) -> MagicMock:
    result = MagicMock()
    result.rowcount = rowcount
    # Claim and ledger lookups share this stubbed session; an empty row set
    # means the key has no prior refund to replay, report, or order after.
    result.first.return_value = None
    result.one.return_value = None
    return result


@pytest.mark.asyncio
async def test_refund_x_cashu_returns_token() -> None:
    x_cashu_token = "cashuAtest_token_value"
    in_tx = _make_cashu_tx(
        token=x_cashu_token, amount=0, unit="msat", type="in", request_id="req-abc"
    )
    out_tx = _make_cashu_tx(
        token="cashuArefund_token",
        amount=1000,
        unit="msat",
        type="out",
        request_id="req-abc",
    )

    session = MagicMock()
    session.exec = AsyncMock(
        side_effect=[_exec_result(in_tx), _exec_result(out_tx), _update_result(1)]
    )
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    result = await refund_wallet_endpoint(
        authorization="Bearer sk-somekey",
        x_cashu=x_cashu_token,
        session=session,
    )

    assert isinstance(result, JSONResponse)
    body = json.loads(result.body)
    assert body["token"] == "cashuArefund_token"
    assert body["msats"] == "1000"
    assert result.headers["X-Cashu"] == "cashuArefund_token"


@pytest.mark.asyncio
async def test_refund_x_cashu_sat_unit() -> None:
    x_cashu_token = "cashuAsat_token"
    in_tx = _make_cashu_tx(
        token=x_cashu_token, amount=0, unit="sat", type="in", request_id="req-sat"
    )
    out_tx = _make_cashu_tx(
        token="cashuArefund_sat",
        amount=500,
        unit="sat",
        type="out",
        request_id="req-sat",
    )

    session = MagicMock()
    session.exec = AsyncMock(
        side_effect=[_exec_result(in_tx), _exec_result(out_tx), _update_result(1)]
    )
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    result = await refund_wallet_endpoint(
        authorization="Bearer sk-somekey",
        x_cashu=x_cashu_token,
        session=session,
    )

    assert isinstance(result, JSONResponse)
    body = json.loads(result.body)
    assert body["token"] == "cashuArefund_sat"
    assert body["sats"] == "500"
    assert "msats" not in body
    assert result.headers["X-Cashu"] == "cashuArefund_sat"


@pytest.mark.asyncio
async def test_refund_x_cashu_not_found_raises_404() -> None:
    from fastapi import HTTPException

    session = MagicMock()
    session.exec = AsyncMock(return_value=_exec_result(None))

    with pytest.raises(HTTPException) as exc_info:
        await refund_wallet_endpoint(
            authorization="Bearer sk-somekey",
            x_cashu="cashuAmissing_token",
            session=session,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_refund_x_cashu_pending_raises_425() -> None:
    """in row exists with a request_id but out row not yet created → 425.

    This is the race condition where /v1/wallet/refund is polled while the
    upstream request is still in flight. The endpoint must signal "retry"
    rather than a permanent 404.
    """
    from fastapi import HTTPException

    x_cashu_token = "cashuApending_token"
    in_tx = _make_cashu_tx(
        token=x_cashu_token, amount=0, unit="msat", type="in", request_id="req-pending"
    )

    session = MagicMock()
    session.exec = AsyncMock(side_effect=[_exec_result(in_tx), _exec_result(None)])
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with pytest.raises(HTTPException) as exc_info:
        await refund_wallet_endpoint(
            authorization="Bearer sk-somekey",
            x_cashu=x_cashu_token,
            session=session,
        )

    assert exc_info.value.status_code == 425
    assert exc_info.value.headers == {"Retry-After": "2"}


@pytest.mark.asyncio
async def test_refund_x_cashu_in_tx_without_request_id_raises_404() -> None:
    """in row exists but has no request_id (cannot link to a refund) → 404.

    This is a genuine "no refund will ever exist" case, distinct from the
    pending 425 path.
    """
    from fastapi import HTTPException

    x_cashu_token = "cashuAnoreqid_token"
    in_tx = _make_cashu_tx(
        token=x_cashu_token, amount=0, unit="msat", type="in", request_id=None
    )

    session = MagicMock()
    session.exec = AsyncMock(side_effect=[_exec_result(in_tx)])

    with pytest.raises(HTTPException) as exc_info:
        await refund_wallet_endpoint(
            authorization="Bearer sk-somekey",
            x_cashu=x_cashu_token,
            session=session,
        )

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_refund_x_cashu_swept_raises_410() -> None:
    from fastapi import HTTPException

    in_tx = _make_cashu_tx(
        token="cashuAswept_token",
        amount=0,
        unit="msat",
        type="in",
        request_id="req-swept",
    )
    out_tx = _make_cashu_tx(
        token="cashuAswept",
        amount=100,
        unit="msat",
        type="out",
        request_id="req-swept",
        swept=True,
    )

    session = MagicMock()
    session.exec = AsyncMock(side_effect=[_exec_result(in_tx), _exec_result(out_tx)])

    with pytest.raises(HTTPException) as exc_info:
        await refund_wallet_endpoint(
            authorization="Bearer sk-somekey",
            x_cashu="cashuAswept_token",
            session=session,
        )

    assert exc_info.value.status_code == 410


# ---------------------------------------------------------------------------
# source field defaults
# ---------------------------------------------------------------------------


def test_cashu_transaction_source_defaults_to_x_cashu() -> None:
    tx = CashuTransaction(token="cashuAtest", amount=100, unit="msat")
    assert tx.source == "x-cashu"


def test_cashu_transaction_source_can_be_apikey() -> None:
    tx = CashuTransaction(token="cashuAtest", amount=100, unit="msat", source="apikey")
    assert tx.source == "apikey"


# ---------------------------------------------------------------------------
# apikey-based refund: token logging and CashuTransaction storage
# ---------------------------------------------------------------------------


def _make_api_key(
    balance: int = 5000,
    refund_currency: str | None = "sat",
    refund_mint_url: str | None = None,
    refund_address: str | None = None,
) -> ApiKey:
    key = ApiKey(hashed_key="testhash")
    key.balance = balance
    key.reserved_balance = 0
    key.refund_currency = refund_currency
    key.refund_mint_url = refund_mint_url
    key.refund_address = refund_address
    key.total_spent = 0
    key.total_requests = 0
    return key


@pytest.mark.asyncio
async def test_apikey_refund_returns_persisted_token_after_cache_loss() -> None:
    key = _make_api_key(balance=0, refund_currency="sat")
    refund_token = "cashuApersisted_refund_token"
    refund_tx = _make_cashu_tx(
        token=refund_token,
        amount=5,
        unit="sat",
        type="out",
        request_id=None,
    )
    refund_tx.source = "apikey"
    refund_tx.api_key_hashed_key = key.hashed_key

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.exec = AsyncMock(return_value=_exec_result(refund_tx))
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch("routstr.refund.latest_open", AsyncMock(return_value=None)),
        patch("routstr.refund.latest_terminal", AsyncMock(return_value=None)),
        patch("routstr.refund.send_token", AsyncMock()) as mock_send_token,
    ):
        result = await refund_wallet_endpoint(
            authorization="Bearer sk-testhash",
            x_cashu=None,
            session=session,
        )

    assert result == {"token": refund_token, "sats": "5"}
    assert refund_tx.collected is True
    session.add.assert_called_once_with(refund_tx)
    session.commit.assert_awaited_once()
    mock_send_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_apikey_refund_rejects_persisted_token_after_sweep() -> None:
    from fastapi import HTTPException

    key = _make_api_key(balance=0, refund_currency="sat")
    refund_tx = _make_cashu_tx(
        token="cashuAswept_apikey_refund",
        amount=5,
        unit="sat",
        request_id=None,
        swept=True,
    )
    refund_tx.source = "apikey"
    refund_tx.api_key_hashed_key = key.hashed_key

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.exec = AsyncMock(return_value=_exec_result(refund_tx))
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch("routstr.refund.latest_open", AsyncMock(return_value=None)),
        patch("routstr.refund.latest_terminal", AsyncMock(return_value=None)),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await refund_wallet_endpoint(
                authorization="Bearer sk-testhash",
                x_cashu=None,
                session=session,
            )

    assert exc_info.value.status_code == 410
    assert exc_info.value.detail == "Refund has been swept"
    session.add.assert_not_called()
    session.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_apikey_refund_stores_cashu_transaction_with_apikey_source() -> None:
    key = _make_api_key(balance=5000, refund_currency="sat")
    refund_token = "cashuArefund_apikey_token"

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.exec = AsyncMock(return_value=_update_result(1))
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch("routstr.refund.renew_lease", AsyncMock()),
        patch(
            "routstr.refund.send_token", AsyncMock(return_value=refund_token)
        ) as mock_send_token,
        patch("routstr.refund.store_cashu_transaction", AsyncMock()) as mock_store,
    ):
        result = await refund_wallet_endpoint(
            authorization="Bearer sk-testhash",
            x_cashu=None,
            session=session,
        )

    mock_send_token.assert_awaited_once()
    assert isinstance(result, dict)
    assert result["token"] == refund_token

    mock_store.assert_awaited_once()
    call_kwargs = mock_store.call_args.kwargs
    assert call_kwargs["source"] == "apikey"
    assert call_kwargs["token"] == refund_token
    assert call_kwargs["typ"] == "out"
    assert call_kwargs["api_key_hashed_key"] == key.hashed_key


@pytest.mark.asyncio
async def test_apikey_refund_logs_token() -> None:
    key = _make_api_key(balance=5000, refund_currency="sat")
    refund_token = "cashuAlogged_token"

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.exec = AsyncMock(return_value=_update_result(1))
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch("routstr.refund.renew_lease", AsyncMock()),
        patch(
            "routstr.refund.send_token", AsyncMock(return_value=refund_token)
        ) as mock_send_token,
        patch("routstr.refund.store_cashu_transaction", AsyncMock()),
        patch("routstr.refund.logger") as mock_logger,
    ):
        await refund_wallet_endpoint(
            authorization="Bearer sk-testhash",
            x_cashu=None,
            session=session,
        )

    mock_send_token.assert_awaited_once()
    calls = [str(c) for c in mock_logger.info.call_args_list]
    assert any("refund paid" in c for c in calls)


@pytest.mark.asyncio
async def test_apikey_refund_log_identifies_the_claim() -> None:
    key = _make_api_key(balance=5000, refund_currency="sat")
    refund_token = "cashuApath_token"

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.exec = AsyncMock(return_value=_update_result(1))
    session.add = MagicMock()
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch("routstr.refund.renew_lease", AsyncMock()),
        patch(
            "routstr.refund.send_token", AsyncMock(return_value=refund_token)
        ) as mock_send_token,
        patch("routstr.refund.store_cashu_transaction", AsyncMock()),
        patch("routstr.refund.logger") as mock_logger,
    ):
        await refund_wallet_endpoint(
            authorization="Bearer sk-testhash",
            x_cashu=None,
            session=session,
        )

    mock_send_token.assert_awaited_once()
    paid_calls = [
        c
        for c in mock_logger.info.call_args_list
        if c.args and "refund paid" in c.args[0]
    ]
    assert len(paid_calls) == 1
    extra = paid_calls[0].kwargs.get("extra", {})
    assert extra.get("method") == "cashu"
    assert extra.get("refund_id")


@pytest.mark.asyncio
async def test_apikey_refund_rejects_on_concurrent_balance_change() -> None:
    """When the debit CAS fails (rowcount=0), no token is minted and 409 is returned."""
    from fastapi import HTTPException

    key = _make_api_key(balance=5000, refund_currency="sat")

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    # Debit returns rowcount=0 → balance changed concurrently
    session.exec = AsyncMock(return_value=_update_result(0))
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    mock_send_token = AsyncMock(return_value="cashuAshould_not_be_minted")

    with (
        patch("routstr.refund.send_token", mock_send_token),
        patch("routstr.refund.store_cashu_transaction", AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await refund_wallet_endpoint(
                authorization="Bearer sk-testhash",
                x_cashu=None,
                session=session,
            )

    assert exc_info.value.status_code == 409
    # Crucially: send_token must NOT have been called
    mock_send_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_credit_balance_stores_apikey_transaction_history() -> None:
    key = _make_api_key(balance=1000)
    session = MagicMock()
    session.exec = AsyncMock(return_value=_update_result(1))
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.flush = AsyncMock()
    session.refresh = AsyncMock()

    with patch(
        "routstr.wallet.recieve_token",
        AsyncMock(return_value=(100, "sat", "https://mint.example")),
    ):
        amount = await credit_balance("cashuAtopup_token", key, session)

    assert amount == 100_000
    stored = session.add.call_args.args[0]
    assert isinstance(stored, CashuTransaction)
    assert stored.type == "in"
    assert stored.source == "apikey"
    assert stored.api_key_hashed_key == key.hashed_key
    assert stored.amount == 100
    assert stored.unit == "sat"
    assert stored.token == "cashuAtopup_token"
    assert stored.mint_url == "https://mint.example"


@pytest.mark.asyncio
async def test_apikey_refund_restores_balance_on_mint_failure() -> None:
    """When debit succeeds but minting fails, balance must be restored."""
    from fastapi import HTTPException

    key = _make_api_key(balance=5000, refund_currency="sat")

    # First exec call = debit (succeeds), second = restore
    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    # claim lookup, claim ordering, debit, claim close, balance restore
    session.exec = AsyncMock(side_effect=[_update_result(1)] * 5)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch("routstr.refund.renew_lease", AsyncMock()),
        patch(
            "routstr.refund.send_token",
            AsyncMock(side_effect=MintConnectionError("raw mint outage detail")),
        ) as mock_send_token,
        patch("routstr.refund.store_cashu_transaction", AsyncMock()),
        patch("routstr.refund.logger"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await refund_wallet_endpoint(
                authorization="Bearer sk-testhash",
                x_cashu=None,
                session=session,
            )

    mock_send_token.assert_awaited_once()
    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Mint service unavailable"
    assert "raw mint outage detail" not in exc_info.value.detail
    # claim lookup, claim ordering, debit, claim close, balance restore
    assert session.exec.await_count == 5


@pytest.mark.asyncio
async def test_apikey_refund_generic_failure_is_sanitized_500() -> None:
    """Unexpected send-side failures restore balance without leaking exception text."""
    from fastapi import HTTPException

    key = _make_api_key(balance=5000, refund_currency="sat")
    raw_error = "database secret token raw-mint-response"

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    # claim lookup, claim ordering, debit, claim close, balance restore
    session.exec = AsyncMock(side_effect=[_update_result(1)] * 5)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch("routstr.refund.renew_lease", AsyncMock()),
        patch(
            "routstr.refund.send_token", AsyncMock(side_effect=RuntimeError(raw_error))
        ) as mock_send_token,
        patch("routstr.refund.store_cashu_transaction", AsyncMock()),
        patch("routstr.refund.logger"),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await refund_wallet_endpoint(
                authorization="Bearer sk-testhash",
                x_cashu=None,
                session=session,
            )

    mock_send_token.assert_awaited_once()
    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Refund failed"
    assert raw_error not in exc_info.value.detail
    assert session.exec.await_count == 5


# ---------------------------------------------------------------------------
# no-create guarantee: fresh Cashu/unknown sk- tokens must not create API keys
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_refund_fresh_cashu_bearer_returns_401() -> None:
    """Fresh Cashu token not in DB must get 401, never create a new ApiKey."""
    from fastapi import HTTPException

    session = MagicMock()
    session.get = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as exc_info:
        await refund_wallet_endpoint(
            authorization="Bearer cashuAfresh_never_deposited_token",
            x_cashu=None,
            session=session,
        )

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == {
        "error": {
            "message": "Key not found. Deposit first via /v1/wallet/create before requesting a refund.",
            "type": "invalid_request_error",
            "code": "key_not_found",
        }
    }
    session.get.assert_awaited_once()
    # No add/commit → no key was persisted
    session.add.assert_not_called()
    session.commit.assert_not_called()


@pytest.mark.asyncio
async def test_refund_unknown_sk_bearer_returns_401() -> None:
    """Unknown sk- key not in DB must get 401."""
    from fastapi import HTTPException

    session = MagicMock()
    session.get = AsyncMock(return_value=None)

    with pytest.raises(HTTPException) as exc_info:
        await refund_wallet_endpoint(
            authorization="Bearer sk-unknownhash",
            x_cashu=None,
            session=session,
        )

    assert exc_info.value.status_code == 401
    session.get.assert_awaited_once()


# --- Topup redemption error taxonomy (POST /v1/wallet/topup) ------------------


def _envelope(exc: HTTPException) -> dict:
    """Extract the error object from a top-up HTTPException."""
    detail = exc.detail
    assert isinstance(detail, dict), f"detail is not a dict: {detail!r}"
    assert "error" in detail, f"missing 'error' key in detail: {detail!r}"
    return detail["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_type", "expected_code", "expected_message"),
    [
        (
            httpx.ConnectError("All connection attempts failed"),
            "mint_unreachable",
            "cashu_mint_unreachable",
            "Cashu mint is unreachable; retry later",
        ),
        (
            MintConnectionError("connect to mint refused"),
            "mint_unreachable",
            "cashu_mint_unreachable",
            "Cashu mint is unreachable; retry later",
        ),
        (
            TimeoutError("timed out connecting to mint"),
            "mint_timeout",
            "cashu_mint_timeout",
            "Cashu mint did not respond in time; retry later",
        ),
    ],
)
async def test_topup_mint_unreachable_returns_503(
    error: Exception, expected_type: str, expected_code: str, expected_message: str
) -> None:
    """A down mint must surface 503 (retryable), not 400 or 500 — the token is
    fine, so the client should retry once the mint recovers."""
    from fastapi import HTTPException

    key = _make_api_key(balance=1000)
    session = MagicMock()

    with (
        patch("routstr.balance.credit_balance", AsyncMock(side_effect=error)),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await topup_wallet_endpoint(
                cashu_token="cashuAtoken", key=key, session=session
            )

    assert exc_info.value.status_code == 503
    err = _envelope(exc_info.value)
    assert err["type"] == expected_type
    assert err["code"] == expected_code
    assert err["message"] == expected_message


@pytest.mark.asyncio
async def test_topup_unreachable_source_mint_explains_why_fallback_is_impossible() -> (
    None
):
    from fastapi import HTTPException

    from routstr.wallet import SourceMintConnectionError

    key = _make_api_key(balance=1000)
    session = MagicMock()
    error = SourceMintConnectionError("Issuing Cashu mint is unreachable")

    with (
        patch("routstr.balance.credit_balance", AsyncMock(side_effect=error)),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await topup_wallet_endpoint(
                cashu_token="cashuAtoken", key=key, session=session
            )

    assert exc_info.value.status_code == 503
    err = _envelope(exc_info.value)
    assert err["type"] == "mint_unreachable"
    assert err["code"] == "cashu_source_mint_unreachable"
    assert "retry later" in err["message"]


@pytest.mark.asyncio
async def test_topup_already_spent_still_returns_400() -> None:
    """Regression: the mint-unreachable short-circuit must not swallow the
    existing ValueError substring buckets."""
    from fastapi import HTTPException

    key = _make_api_key(balance=1000)
    session = MagicMock()

    with (
        patch(
            "routstr.balance.credit_balance",
            AsyncMock(side_effect=ValueError("Token already spent")),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await topup_wallet_endpoint(
                cashu_token="cashuAtoken", key=key, session=session
            )

    assert exc_info.value.status_code == 400
    err = _envelope(exc_info.value)
    assert err["type"] == "token_already_spent"
    assert err["code"] == "cashu_token_already_spent"
    assert err["message"] == "Cashu token already spent"


@pytest.mark.asyncio
async def test_topup_zero_value_returns_400_zero_value_message() -> None:
    """A dust/zero redemption maps to the documented zero-value message, not the
    generic redemption-failed one."""
    from fastapi import HTTPException

    key = _make_api_key(balance=1000)
    session = MagicMock()

    with (
        patch(
            "routstr.balance.credit_balance",
            AsyncMock(
                side_effect=ValueError(
                    "Redeemed token amount must be positive, got 0 msats"
                )
            ),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await topup_wallet_endpoint(
                cashu_token="cashuAtoken", key=key, session=session
            )

    assert exc_info.value.status_code == 400
    err = _envelope(exc_info.value)
    assert err["type"] == "cashu_error"
    assert err["code"] == "cashu_token_zero_value"
    assert err["message"] == "Failed to redeem Cashu token: token yielded no value"


@pytest.mark.asyncio
async def test_topup_token_consumed_returns_500() -> None:
    """A post-redemption crediting failure (token spent) is a non-retryable 500,
    not a 4xx that invites a retry."""
    from fastapi import HTTPException

    from routstr.wallet import TokenConsumedError

    key = _make_api_key(balance=1000)
    session = MagicMock()

    with (
        patch(
            "routstr.balance.credit_balance",
            AsyncMock(side_effect=TokenConsumedError("credit failed")),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await topup_wallet_endpoint(
                cashu_token="cashuAtoken", key=key, session=session
            )

    assert exc_info.value.status_code == 500
    err = _envelope(exc_info.value)
    assert err["type"] == "token_consumed"
    assert err["code"] == "cashu_token_consumed"
    assert err["message"] == (
        "Token was redeemed but could not be credited; do not retry"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_status", "expected_type", "expected_code", "expected_message"),
    [
        (
            ValueError(
                "Failed to estimate fees: Fees (7 sat) exceed token amount (5 sat)"
            ),
            422,
            "mint_error",
            "cashu_token_swap_fees_exceed_amount",
            "Token value is too small to cover swap fees",
        ),
        (
            ValueError("Token amount (5 sat) is insufficient to cover melt fees."),
            422,
            "mint_error",
            "cashu_token_swap_fees_exceed_amount",
            "Token value is too small to cover swap fees",
        ),
    ],
)
async def test_topup_fee_and_swap_failures_return_422(
    error: Exception,
    expected_status: int,
    expected_type: str,
    expected_code: str,
    expected_message: str,
) -> None:
    """Fee/swap failures map to 422 (shared taxonomy), matching the bearer and
    X-Cashu paths — previously top-up flattened these to 400."""
    from fastapi import HTTPException

    key = _make_api_key(balance=1000)
    session = MagicMock()

    with (
        patch("routstr.balance.credit_balance", AsyncMock(side_effect=error)),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await topup_wallet_endpoint(
                cashu_token="cashuAtoken", key=key, session=session
            )

    assert exc_info.value.status_code == expected_status
    err = _envelope(exc_info.value)
    assert err["type"] == expected_type
    assert err["code"] == expected_code
    assert err["message"] == expected_message


@pytest.mark.asyncio
async def test_topup_unexpected_non_valueerror_returns_500() -> None:
    """A non-ValueError, non-transport fault is an internal error (500), not a
    sanitized 400 — the merged except must preserve this."""
    from fastapi import HTTPException

    key = _make_api_key(balance=1000)
    session = MagicMock()

    with (
        patch(
            "routstr.balance.credit_balance",
            AsyncMock(side_effect=RuntimeError("db exploded")),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await topup_wallet_endpoint(
                cashu_token="cashuAtoken", key=key, session=session
            )

    assert exc_info.value.status_code == 500
    err = _envelope(exc_info.value)
    assert err["type"] == "api_error"
    assert err["code"] == "internal_error"
    assert err["message"] == "Internal error during token redemption"


@pytest.mark.asyncio
async def test_apikey_refund_ambiguous_melt_does_not_restore_balance() -> None:
    """An ambiguous LNURL melt may still settle: the debit must be kept."""
    from fastapi import HTTPException

    from routstr.payment.lnurl import MeltOutcomeAmbiguousError

    key = _make_api_key(balance=5000, refund_address="user@ln.example.com")

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.exec = AsyncMock(return_value=_update_result(1))
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch(
            "routstr.refund.send_to_lnurl",
            AsyncMock(side_effect=MeltOutcomeAmbiguousError("outcome is ambiguous")),
        ),
        patch("routstr.refund.release", AsyncMock()) as mock_restore,
        patch("routstr.refund.get_lnurl_data", AsyncMock()),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await refund_wallet_endpoint(
                authorization="Bearer sk-testhash",
                x_cashu=None,
                session=session,
            )

    assert exc_info.value.status_code == 502
    mock_restore.assert_not_awaited()


@pytest.mark.asyncio
async def test_apikey_refund_clean_failure_still_restores_balance() -> None:
    """A definitively failed melt must keep restoring the debited balance."""
    from fastapi import HTTPException

    key = _make_api_key(balance=5000, refund_address="user@ln.example.com")

    session = MagicMock()
    session.get = AsyncMock(return_value=key)
    session.exec = AsyncMock(return_value=_update_result(1))
    session.commit = AsyncMock()
    session.rollback = AsyncMock()

    with (
        patch(
            "routstr.refund.send_to_lnurl",
            AsyncMock(side_effect=RuntimeError("mint rejected melt")),
        ),
        patch("routstr.refund.release", AsyncMock()) as mock_restore,
        patch("routstr.refund.get_lnurl_data", AsyncMock()),
    ):
        with pytest.raises(HTTPException):
            await refund_wallet_endpoint(
                authorization="Bearer sk-testhash",
                x_cashu=None,
                session=session,
            )

    mock_restore.assert_awaited_once()


# --- deposit replay ---------------------------------------------------------


def _deposit_row(token: str = "cashuAtoken", amount: int = 500) -> CashuTransaction:
    row = _make_cashu_tx(token=token, amount=amount, unit="sat", type="in", request_id=None)
    row.source = "apikey"
    return row


def _session_answering_ledger(row: CashuTransaction | None) -> MagicMock:
    """Session whose deposit lookup finds ``row`` and whose writes are inert."""
    session = MagicMock()
    session.get = AsyncMock(return_value=row)
    empty = MagicMock()
    empty.first.return_value = None
    session.exec = AsyncMock(return_value=empty)
    session.commit = AsyncMock()
    session.rollback = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.mark.asyncio
async def test_replayed_topup_answers_from_the_ledger_without_redeeming() -> None:
    """A retry of a credited deposit must not touch the mint again.

    The mint would refuse the token as already spent, which the caller cannot
    tell apart from "never credited". Its own ledger row says otherwise.
    """
    key = _make_api_key(balance=6000)
    row = _deposit_row()
    row.api_key_hashed_key = key.hashed_key
    session = _session_answering_ledger(row)

    with patch("routstr.balance.credit_balance", AsyncMock()) as redeem:
        body = await topup_wallet_endpoint(
            cashu_token="cashuAtoken", key=key, session=session
        )

    assert body == {"msats": 500_000}
    redeem.assert_not_awaited()


@pytest.mark.asyncio
async def test_replay_of_another_keys_deposit_still_redeems() -> None:
    """The ledger answers only for the key that made the deposit."""
    key = _make_api_key(balance=6000)
    row = _deposit_row()
    row.api_key_hashed_key = "somebody-else"
    session = _session_answering_ledger(row)

    with patch("routstr.balance.credit_balance", AsyncMock(return_value=500_000)) as redeem:
        body = await topup_wallet_endpoint(
            cashu_token="cashuAtoken", key=key, session=session
        )

    assert body == {"msats": 500_000}
    redeem.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_ledger_lookup_failure_does_not_block_a_first_deposit() -> None:
    """Degrading the replay must never cost the caller their deposit."""
    key = _make_api_key(balance=6000)
    session = MagicMock()
    session.get = AsyncMock(side_effect=RuntimeError("ledger unavailable"))

    with patch("routstr.balance.credit_balance", AsyncMock(return_value=500_000)) as redeem:
        body = await topup_wallet_endpoint(
            cashu_token="cashuAtoken", key=key, session=session
        )

    assert body == {"msats": 500_000}
    redeem.assert_awaited_once()
