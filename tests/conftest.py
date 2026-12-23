"""Shared pytest configuration for the whole suite.

A fixed, valid ``ROUTSTR_SECRET_KEY`` is set before any app import so that
secret encryption is deterministic across the suite and the mandatory-key
fail-fast does not break app-boot tests. Tests that need a different key (or an
absent one) override this per-test via ``monkeypatch``.
"""

import os
from pathlib import Path
from typing import Iterator

import pytest

# Valid Fernet keys; KEY_A is the suite default, KEY_B is for wrong-key tests.
TEST_SECRET_KEY = "l_Tkp-7xmjcQ-IFhr6qhILrU8HPRbEmYMrfSbo_5srU="
TEST_SECRET_KEY_ALT = "_Teyrky_iToeDK51Tj1FsI9MJ340_cqKGmeher-a7MQ="

os.environ.setdefault("ROUTSTR_SECRET_KEY", TEST_SECRET_KEY)
# litellm otherwise downloads its cost map on import, so upstream edits to that
# file change the rates and context windows the tests assert on.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")


@pytest.fixture(autouse=True)
def _isolate_terminal_loss_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TERMINAL_OUTCOME_LOSS_DIR", str(tmp_path / "terminal-losses"))


@pytest.fixture(autouse=True)
def _isolate_redemption_negative_cache() -> Iterator[None]:
    """Clear the process-wide negative cache between tests.

    The cache deliberately persists terminal redemption failures across
    requests; without this fixture a test that burns a token would poison
    every later test reusing the same token string.
    """
    from routstr.redemption_cache import redemption_negative_cache

    redemption_negative_cache.clear()
    yield
    redemption_negative_cache.clear()


@pytest.fixture(autouse=True)
def _isolate_upstream_cooldowns() -> Iterator[None]:
    """Clear process-wide upstream cooldowns so one test's failures can't skip providers in the next."""
    from routstr.upstream.cooldown import reset_cooldowns

    reset_cooldowns()
    yield
    reset_cooldowns()


@pytest.fixture(autouse=True)
def _isolate_lnurl_payout_state() -> Iterator[None]:
    """Clear learned melt fee reserves and invoice request times so one test's
    sends can't size or delay the next test's invoice."""
    from routstr.payment.lnurl import _LAST_INVOICE_REQUEST, _LAST_MELT_FEE_RESERVE

    _LAST_MELT_FEE_RESERVE.clear()
    _LAST_INVOICE_REQUEST.clear()
    yield
    _LAST_MELT_FEE_RESERVE.clear()
    _LAST_INVOICE_REQUEST.clear()
