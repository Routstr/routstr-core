"""Persisted mint preferences must not bypass the configured trusted set."""

import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from routstr.core.settings import settings
from routstr.lightning import _invoice_creation_error, _request_mint_with_fallback
from routstr.mint import MintCooldownError, MintError, is_mint_rate_limited
from routstr.wallet import MintConnectionError, _wallet_mint_load_errors

TRUSTED = "https://good-mint.example.com"
UNTRUSTED = "https://removed-mint.example.com"


async def test_untrusted_allowed_mints_fall_back_to_trusted_set() -> None:
    attempted: list[str] = []

    async def fake_get_wallet(mint_url: str, unit: str, **kwargs: object) -> None:
        attempted.append(mint_url)
        raise ConnectionError("unreachable in test")

    with (
        patch.object(settings, "primary_mint", TRUSTED),
        patch.object(settings, "cashu_mints", [TRUSTED]),
        patch("routstr.lightning.get_wallet", AsyncMock(side_effect=fake_get_wallet)),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
    ):
        with pytest.raises(Exception):
            await _request_mint_with_fallback(10, allowed_mints=[UNTRUSTED])

    assert UNTRUSTED not in attempted
    assert attempted == [TRUSTED]


async def test_mint_quote_timeout_is_not_retried() -> None:
    wallet = MagicMock()
    wallet.request_mint = AsyncMock(side_effect=httpx.ReadTimeout("response lost"))

    with (
        patch.object(settings, "primary_mint", TRUSTED),
        patch.object(settings, "cashu_mints", [TRUSTED]),
        patch.object(settings, "mint_retry_max_attempts", 3),
        patch("routstr.lightning.get_wallet", AsyncMock(return_value=wallet)),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
        pytest.raises(Exception),
    ):
        await _request_mint_with_fallback(10)

    wallet.request_mint.assert_awaited_once_with(10)


async def test_trusted_allowed_mints_are_used_verbatim() -> None:
    attempted: list[str] = []

    async def fake_get_wallet(mint_url: str, unit: str, **kwargs: object) -> None:
        attempted.append(mint_url)
        raise ConnectionError("unreachable in test")

    with (
        patch.object(settings, "primary_mint", TRUSTED),
        patch.object(settings, "cashu_mints", [TRUSTED, "https://other.example.com"]),
        patch("routstr.lightning.get_wallet", AsyncMock(side_effect=fake_get_wallet)),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
    ):
        with pytest.raises(Exception):
            await _request_mint_with_fallback(10, allowed_mints=[TRUSTED])

    assert attempted == [TRUSTED]


async def test_all_cooling_down_mints_preserve_rate_limit_error() -> None:
    with (
        patch.object(settings, "primary_mint", TRUSTED),
        patch.object(settings, "cashu_mints", [TRUSTED]),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=30.0),
    ):
        with pytest.raises(MintCooldownError) as caught:
            await _request_mint_with_fallback(10)

    assert is_mint_rate_limited(caught.value)


KEY_MINT = "https://key-mint.example.com"
OTHER_MINT = "https://other-mint.example.com"


def _quote_wallet(mint_url: str) -> MagicMock:
    wallet = MagicMock()
    wallet.request_mint = AsyncMock(
        return_value=MagicMock(request=f"lnbc-{mint_url}", quote=f"quote-{mint_url}")
    )
    return wallet


async def _request_with_failing_key_mint(
    key_mint_failure: Exception, *, fail_on: str
) -> tuple[tuple[str, str, str], list[str]]:
    """Request a quote with KEY_MINT first; KEY_MINT fails at ``fail_on``."""
    attempted: list[str] = []
    key_wallet = _quote_wallet(KEY_MINT)
    if fail_on == "request_mint":
        key_wallet.request_mint = AsyncMock(side_effect=key_mint_failure)

    async def fake_get_wallet(mint_url: str, unit: str, **kwargs: object) -> object:
        attempted.append(mint_url)
        if mint_url == KEY_MINT:
            if fail_on == "get_wallet":
                raise key_mint_failure
            return key_wallet
        return _quote_wallet(mint_url)

    with (
        patch.object(settings, "primary_mint", OTHER_MINT),
        patch.object(settings, "cashu_mints", [OTHER_MINT, KEY_MINT]),
        patch("routstr.lightning.get_wallet", AsyncMock(side_effect=fake_get_wallet)),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
    ):
        result = await _request_mint_with_fallback(
            10, allowed_mints=[KEY_MINT, OTHER_MINT]
        )
    return result, attempted


async def test_unreachable_key_mint_falls_back_to_next_trusted_mint() -> None:
    result, attempted = await _request_with_failing_key_mint(
        ConnectionError("key mint down"), fail_on="get_wallet"
    )

    assert attempted == [KEY_MINT, OTHER_MINT]
    assert result == (f"lnbc-{OTHER_MINT}", f"quote-{OTHER_MINT}", OTHER_MINT)


async def test_mint_with_bolt11_minting_disabled_falls_back() -> None:
    result, attempted = await _request_with_failing_key_mint(
        MintError("Minting with bolt11 is disabled.", 20001), fail_on="request_mint"
    )

    assert attempted == [KEY_MINT, OTHER_MINT]
    assert result[2] == OTHER_MINT


async def test_mint_http_error_on_quote_falls_back() -> None:
    request = httpx.Request("POST", f"{KEY_MINT}/v1/mint/quote/bolt11")
    error = httpx.HTTPStatusError(
        "bad gateway", request=request, response=httpx.Response(502, request=request)
    )
    result, _ = await _request_with_failing_key_mint(error, fail_on="request_mint")

    assert result[2] == OTHER_MINT


async def test_mint_without_a_sat_keyset_falls_back() -> None:
    # cashu raises a bare Exception when the mint serves no keyset for the unit;
    # get_wallet caches it as a mint load error.
    error = Exception("No active keyset found for unit sat.")
    with patch.dict(_wallet_mint_load_errors, {f"{KEY_MINT}_sat": (0.0, error)}):
        result, attempted = await _request_with_failing_key_mint(
            error, fail_on="get_wallet"
        )

    assert attempted == [KEY_MINT, OTHER_MINT]
    assert result[2] == OTHER_MINT


async def test_local_wallet_db_error_is_raised_without_fallback() -> None:
    with pytest.raises(sqlite3.OperationalError):
        await _request_with_failing_key_mint(
            sqlite3.OperationalError("database is locked"), fail_on="get_wallet"
        )


async def test_local_error_on_quote_is_raised_without_fallback() -> None:
    with pytest.raises(TypeError):
        await _request_with_failing_key_mint(
            TypeError("bug in our code"), fail_on="request_mint"
        )


def _disabled_wallet(error: MintError) -> MagicMock:
    wallet = MagicMock()
    wallet.request_mint = AsyncMock(side_effect=error)
    return wallet


async def test_all_mints_failing_raise_the_last_mint_error() -> None:
    first = MintError("Minting with bolt11 is disabled.", 20001)
    last = MintError("Minting with bolt11 is disabled.", 20001)

    async def fake_get_wallet(mint_url: str, unit: str, **kwargs: object) -> object:
        return _disabled_wallet(first if mint_url == KEY_MINT else last)

    with (
        patch.object(settings, "primary_mint", OTHER_MINT),
        patch.object(settings, "cashu_mints", [OTHER_MINT, KEY_MINT]),
        patch("routstr.lightning.get_wallet", AsyncMock(side_effect=fake_get_wallet)),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
        pytest.raises(MintError) as caught,
    ):
        await _request_mint_with_fallback(10, allowed_mints=[KEY_MINT, OTHER_MINT])

    assert caught.value is last
    mapped = _invoice_creation_error(caught.value, structured=True)
    assert mapped.status_code == 500
    assert mapped.detail["error"]["code"] == "invoice_creation_failed"  # type: ignore[index]


@pytest.mark.parametrize(
    "order",
    [[KEY_MINT, OTHER_MINT], [OTHER_MINT, KEY_MINT]],
    ids=["down-first", "down-last"],
)
async def test_unreachable_and_disabled_mints_are_retryable_in_any_order(
    order: list[str],
) -> None:
    # KEY_MINT is down, OTHER_MINT has bolt11 minting disabled.
    async def fake_get_wallet(mint_url: str, unit: str, **kwargs: object) -> object:
        if mint_url == KEY_MINT:
            raise ConnectionError("key mint down")
        return _disabled_wallet(MintError("Minting with bolt11 is disabled.", 20001))

    with (
        patch.object(settings, "primary_mint", OTHER_MINT),
        patch.object(settings, "cashu_mints", [OTHER_MINT, KEY_MINT]),
        patch("routstr.lightning.get_wallet", AsyncMock(side_effect=fake_get_wallet)),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
        pytest.raises(MintConnectionError) as caught,
    ):
        await _request_mint_with_fallback(10, allowed_mints=order)

    mapped = _invoice_creation_error(caught.value, structured=True)
    assert mapped.status_code == 503
    assert mapped.detail["error"]["code"] == "lightning_mint_unreachable"  # type: ignore[index]


async def test_cooling_down_and_disabled_mints_stay_retryable() -> None:
    async def fake_get_wallet(mint_url: str, unit: str, **kwargs: object) -> object:
        return _disabled_wallet(MintError("Minting with bolt11 is disabled.", 20001))

    with (
        patch.object(settings, "primary_mint", OTHER_MINT),
        patch.object(settings, "cashu_mints", [OTHER_MINT, KEY_MINT]),
        patch("routstr.lightning.get_wallet", AsyncMock(side_effect=fake_get_wallet)),
        patch(
            "routstr.lightning.mint_cooldown_remaining",
            side_effect=lambda mint_url: 30.0 if mint_url == KEY_MINT else 0.0,
        ),
        pytest.raises(MintConnectionError),
    ):
        await _request_mint_with_fallback(10, allowed_mints=[KEY_MINT, OTHER_MINT])


async def test_all_mints_unreachable_still_map_to_mint_unreachable() -> None:
    with (
        patch.object(settings, "primary_mint", OTHER_MINT),
        patch.object(settings, "cashu_mints", [OTHER_MINT, KEY_MINT]),
        patch(
            "routstr.lightning.get_wallet",
            AsyncMock(side_effect=ConnectionError("down")),
        ),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
        pytest.raises(MintConnectionError) as caught,
    ):
        await _request_mint_with_fallback(10, allowed_mints=[KEY_MINT, OTHER_MINT])

    mapped = _invoice_creation_error(caught.value, structured=True)
    assert mapped.status_code == 503
