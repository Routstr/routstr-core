"""Persisted mint preferences must not bypass the configured trusted set."""

from unittest.mock import AsyncMock, MagicMock, Mock, patch

import httpx
import pytest

from routstr.core.settings import settings
from routstr.lightning import _request_mint_with_fallback
from routstr.mint import MintCooldownError, is_mint_rate_limited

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


@pytest.mark.asyncio
async def test_allowed_mints_fall_back_when_first_is_cooling_down() -> None:
    secondary = "https://fallback-mint.example.com"
    quote = Mock(request="lnbc1fallback", quote="quote_fallback")
    secondary_wallet = Mock()
    secondary_wallet.request_mint = AsyncMock(return_value=quote)

    with (
        patch.object(settings, "primary_mint", TRUSTED),
        patch.object(settings, "cashu_mints", [TRUSTED, secondary]),
        patch.object(settings, "mint_max_concurrency", 0),
        patch.object(settings, "mint_operation_timeout_seconds", 0),
        patch(
            "routstr.lightning.mint_cooldown_remaining",
            side_effect=lambda mint_url: 30.0 if mint_url == TRUSTED else 0.0,
        ),
        patch("routstr.lightning.get_wallet", AsyncMock(return_value=secondary_wallet)),
    ):
        bolt11, quote_id, mint_url = await _request_mint_with_fallback(
            10, allowed_mints=[TRUSTED, secondary]
        )

    assert mint_url == secondary
    assert bolt11 == "lnbc1fallback"
    assert quote_id == "quote_fallback"
    secondary_wallet.request_mint.assert_awaited_once_with(10)


@pytest.mark.asyncio
async def test_allowed_mints_fall_back_when_first_is_unreachable() -> None:
    secondary = "https://fallback-mint.example.com"
    quote = Mock(request="lnbc1fallback", quote="quote_fallback")
    primary_wallet = Mock()
    primary_wallet.request_mint = AsyncMock(side_effect=httpx.ConnectError("down"))
    secondary_wallet = Mock()
    secondary_wallet.request_mint = AsyncMock(return_value=quote)
    wallets = {TRUSTED: primary_wallet, secondary: secondary_wallet}

    with (
        patch.object(settings, "primary_mint", TRUSTED),
        patch.object(settings, "cashu_mints", [TRUSTED, secondary]),
        patch.object(settings, "mint_retry_max_attempts", 0),
        patch.object(settings, "mint_max_concurrency", 0),
        patch.object(settings, "mint_operation_timeout_seconds", 0),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=0.0),
        patch(
            "routstr.lightning.get_wallet",
            AsyncMock(side_effect=lambda mint_url, *a, **kw: wallets[mint_url]),
        ),
    ):
        bolt11, quote_id, mint_url = await _request_mint_with_fallback(
            10, allowed_mints=[TRUSTED, secondary]
        )

    assert mint_url == secondary
    assert bolt11 == "lnbc1fallback"
    assert quote_id == "quote_fallback"


async def test_all_cooling_down_mints_preserve_rate_limit_error() -> None:
    with (
        patch.object(settings, "primary_mint", TRUSTED),
        patch.object(settings, "cashu_mints", [TRUSTED]),
        patch("routstr.lightning.mint_cooldown_remaining", return_value=30.0),
    ):
        with pytest.raises(MintCooldownError) as caught:
            await _request_mint_with_fallback(10)

    assert is_mint_rate_limited(caught.value)
