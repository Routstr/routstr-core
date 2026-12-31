import asyncio
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from cashu.core.base import Proof, ProofSpentState
from cashu.wallet.crud import (
    get_proofs,
    invalidate_proof,
    store_proof,
    update_proof,
)

from routstr import checkstate
from routstr.checkstate import _learned_sizes, filter_unspent_proofs
from routstr.mint import MintRateGuard, fail_fast_mint_operations
from routstr.wallet import Wallet


@pytest.fixture(autouse=True)
def isolate() -> Iterator[None]:
    _learned_sizes.clear()
    MintRateGuard._guards.clear()
    yield
    _learned_sizes.clear()
    MintRateGuard._guards.clear()


def proofs(count: int) -> list[Proof]:
    return [Mock(Y=str(i)) for i in range(count)]


def response(batch: list[Proof]) -> SimpleNamespace:
    return SimpleNamespace(
        states=[SimpleNamespace(Y=p.Y, state=ProofSpentState.unspent) for p in batch]
    )


def rejection(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://mint.test/v1/checkstate")
    return httpx.HTTPStatusError(
        "rejected",
        request=request,
        response=httpx.Response(
            status,
            request=request,
            headers={"content-type": "text/html", "retry-after": "120"},
        ),
    )


def wallet(check: Callable[[list[Proof]], object]) -> Mock:
    return Mock(
        url="https://mint.test",
        check_proof_state=AsyncMock(side_effect=check),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [413, 500])
async def test_adapts_and_reuses_size_without_skipping_proofs(status: int) -> None:
    checked: list[Proof] = []

    async def check(batch: list[Proof]) -> SimpleNamespace:
        if len(batch) > 120:
            raise rejection(status)
        checked.extend(batch)
        return response(batch)

    w = wallet(check)
    ps = proofs(1001)
    assert await filter_unspent_proofs(ps, w) == ps
    assert checked == ps
    sizes = [len(c.args[0]) for c in w.check_proof_state.await_args_list]
    assert sizes[:5] == [1000, 500, 250, 125, 62]
    w.check_proof_state.reset_mock()
    assert await filter_unspent_proofs(ps, w) == ps
    assert max(len(c.args[0]) for c in w.check_proof_state.await_args_list) == 62


@pytest.mark.asyncio
async def test_size_fallback_works_inside_cooldown_probe_under_wallet_guard() -> None:
    async def check(batch: list[Proof]) -> SimpleNamespace:
        if len(batch) > 2:
            raise rejection(500)
        return response(batch)

    w = wallet(check)
    MintRateGuard.get(w.url).apply_cooldown(0, reason="transport")
    async with fail_fast_mint_operations():
        ps = proofs(8)
        assert await filter_unspent_proofs(ps, w) == ps
    assert MintRateGuard.get(w.url).cooldown_remaining() == 0


@pytest.mark.asyncio
async def test_429_is_not_a_size_signal() -> None:
    w = wallet(Mock(side_effect=rejection(429)))
    with pytest.raises(httpx.HTTPStatusError):
        await filter_unspent_proofs(proofs(1000), w, retry_on_rate_limit=False)
    assert w.check_proof_state.await_count == 1
    assert not _learned_sizes
    assert MintRateGuard.get(w.url).cooldown_remaining() > 100


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 422, 503])
async def test_other_http_errors_are_not_split(status: int) -> None:
    w = wallet(Mock(side_effect=rejection(status)))
    with pytest.raises(httpx.HTTPStatusError):
        await filter_unspent_proofs(proofs(10), w)
    assert w.check_proof_state.await_count == 1


@pytest.mark.asyncio
async def test_singleton_failure_is_bounded_and_does_not_poison_cache() -> None:
    w = wallet(Mock(side_effect=rejection(500)))
    with pytest.raises(httpx.HTTPStatusError):
        await filter_unspent_proofs(proofs(1000), w)
    assert [len(c.args[0]) for c in w.check_proof_state.await_args_list] == [
        1000,
        500,
        250,
        125,
        62,
        31,
        15,
        7,
        3,
        1,
    ]
    assert not _learned_sizes
    w.db.connect.assert_not_called()


@pytest.mark.asyncio
async def test_request_budget_counts_successes_and_failures() -> None:
    w = wallet(response)
    with (
        patch.object(checkstate, "_DEFAULT_BATCH_SIZE", 1),
        patch.object(checkstate, "_MAX_REQUESTS", 2),
        pytest.raises(ValueError, match="budget"),
    ):
        await filter_unspent_proofs(proofs(3), w)
    assert w.check_proof_state.await_count == 2
    w.db.connect.assert_not_called()


@pytest.mark.asyncio
async def test_total_deadline_cancels_slow_check() -> None:
    async def check(batch: list[Proof]) -> None:
        await asyncio.Event().wait()

    w = wallet(check)
    with (
        patch.object(checkstate, "_SCAN_TIMEOUT_SECONDS", 0.01),
        pytest.raises(TimeoutError),
    ):
        await filter_unspent_proofs(proofs(1), w)
    assert w.check_proof_state.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("malformation", ["missing", "reordered", "unknown"])
async def test_invalid_response_fails_closed(malformation: str) -> None:
    def check(batch: list[Proof]) -> SimpleNamespace:
        result = response(batch)
        if malformation == "missing":
            result.states.pop()
        elif malformation == "reordered":
            result.states.reverse()
        else:
            result.states[0].state = "UNKNOWN"
        return result

    w = wallet(check)
    with pytest.raises(ValueError, match="Invalid proof-state"):
        await filter_unspent_proofs(proofs(3), w)
    w.db.connect.assert_not_called()


async def _stored_wallet(directory: Path, count: int) -> tuple[Wallet, list[Proof]]:
    """A wallet holding ``count`` unreserved proofs in a real wallet database."""
    w = await Wallet.with_db("https://mint.test", db=str(directory), unit="sat")
    stored = [
        Proof(id="ks", amount=1, C=f"C{i}", secret=f"secret-{i}", mint_id="quote")
        for i in range(count)
    ]
    async with w.db.connect() as conn:
        for proof in stored:
            await store_proof(proof, db=w.db, conn=conn)
    w.proofs = list(stored)
    return w, stored


def _report_states(w: Wallet, states: dict[str, ProofSpentState]) -> None:
    async def check(batch: list[Proof]) -> SimpleNamespace:
        return SimpleNamespace(
            states=[
                SimpleNamespace(
                    Y=p.Y, state=states.get(p.secret, ProofSpentState.unspent)
                )
                for p in batch
            ]
        )

    w.check_proof_state = check  # type: ignore[method-assign, assignment]


@pytest.mark.asyncio
async def test_scan_removes_spent_and_leaves_pending_alone(tmp_path: Path) -> None:
    w, ps = await _stored_wallet(tmp_path, 3)
    _report_states(
        w,
        {
            ps[1].secret: ProofSpentState.pending,
            ps[2].secret: ProofSpentState.spent,
        },
    )
    # Another process tagged the row after this wallet's snapshot was taken.
    await update_proof(ps[2], melt_id="melt", db=w.db)

    # A repeated scan of the same stale snapshot changes nothing further.
    for _ in range(2):
        assert await filter_unspent_proofs(ps, w) == ps[:1]
        rows = await get_proofs(db=w.db)
        assert [(p.secret, bool(p.reserved)) for p in rows] == [
            (ps[0].secret, False),
            (ps[1].secret, False),
        ]
        assert w.proofs == ps[:2]
        (used,) = await get_proofs(db=w.db, table="proofs_used")
        assert (used.secret, used.C, used.id, used.amount) == (
            ps[2].secret,
            ps[2].C,
            "ks",
            1,
        )
        assert (used.mint_id, used.melt_id) == ("quote", "melt")


@pytest.mark.asyncio
async def test_scan_leaves_the_inputs_of_a_melt_in_progress(tmp_path: Path) -> None:
    w, ps = await _stored_wallet(tmp_path, 3)
    # A payout took the first coin after this scan's snapshot, and the mint
    # calls it spent before the payment is final.
    row = ps[0].model_copy()
    await w.set_reserved_for_send([row], reserved=True)
    await w.set_reserved_for_melt([row], reserved=True, quote_id="melt")
    _report_states(w, {p.secret: ProofSpentState.spent for p in ps[:2]})

    assert await filter_unspent_proofs(ps, w) == ps[2:]
    assert w.proofs == ps[2:]
    used = await get_proofs(db=w.db, table="proofs_used")
    assert [p.secret for p in used] == [ps[1].secret]

    # The payment fails: releasing it by quote id makes the coin spendable.
    inputs = await get_proofs(db=w.db, melt_id="melt")
    await w.set_reserved_for_melt(inputs, reserved=False, quote_id=None)
    rows = await get_proofs(db=w.db)
    assert [(p.secret, bool(p.reserved)) for p in rows] == [
        (ps[0].secret, False),
        (ps[2].secret, False),
    ]


@pytest.mark.asyncio
async def test_spent_proof_already_in_the_used_table_is_still_removed(
    tmp_path: Path,
) -> None:
    w, ps = await _stored_wallet(tmp_path, 2)
    await invalidate_proof(ps[0], db=w.db)
    await store_proof(ps[0], db=w.db)  # as restoring from the seed does
    _report_states(w, {ps[0].secret: ProofSpentState.spent})

    assert await filter_unspent_proofs(ps, w) == ps[1:]
    assert [p.secret for p in await get_proofs(db=w.db)] == [ps[1].secret]
    assert len(await get_proofs(db=w.db, table="proofs_used")) == 1


@pytest.mark.asyncio
async def test_failed_removal_rolls_back_its_batch_and_can_be_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(checkstate, "_SPENT_DELETE_BATCH", 2)
    w, ps = await _stored_wallet(tmp_path, 6)
    _report_states(w, {p.secret: ProofSpentState.spent for p in ps[:5]})
    async with w.db.connect() as conn:
        await conn.execute(
            """
            CREATE TRIGGER refuse BEFORE DELETE ON proofs
            WHEN OLD.secret = 'secret-3' BEGIN SELECT RAISE(ABORT, 'refused'); END
            """
        )

    with pytest.raises(Exception, match="refused"):
        await filter_unspent_proofs(ps, w)
    # The first batch is committed, the second neither deleted nor recorded.
    assert [p.secret for p in await get_proofs(db=w.db)] == [p.secret for p in ps[2:]]
    assert len(await get_proofs(db=w.db, table="proofs_used")) == 2
    assert w.proofs == ps[2:]

    async with w.db.connect() as conn:
        await conn.execute("DROP TRIGGER refuse")
    assert await filter_unspent_proofs(ps, w) == ps[5:]
    assert w.proofs == ps[5:]
    assert len(await get_proofs(db=w.db, table="proofs_used")) == 5


@pytest.mark.asyncio
async def test_learned_size_is_per_mint_and_expires() -> None:
    w = wallet(response)
    ps = proofs(5)
    _learned_sizes[w.url] = (1, 0)
    other = wallet(response)
    other.url = "https://other.test"
    _learned_sizes[other.url] = (1, float("inf"))
    with patch.object(checkstate, "_DEFAULT_BATCH_SIZE", 2):
        assert await filter_unspent_proofs(ps, w) == ps
        assert [len(c.args[0]) for c in w.check_proof_state.await_args_list] == [
            2,
            2,
            1,
        ]
        assert await filter_unspent_proofs(ps, other) == ps
        assert [len(c.args[0]) for c in other.check_proof_state.await_args_list] == [
            1
        ] * 5


@pytest.mark.asyncio
async def test_smaller_later_batch_failure_does_not_skip_or_return_partial() -> None:
    ps = proofs(9)
    checked: list[Proof] = []

    def check(batch: list[Proof]) -> SimpleNamespace:
        if batch[0] is not ps[0] and len(batch) > 1:
            raise rejection(500)
        checked.extend(batch)
        return response(batch)

    w = wallet(check)
    with patch.object(checkstate, "_DEFAULT_BATCH_SIZE", 4):
        assert await filter_unspent_proofs(ps, w) == ps
    assert checked == ps


@pytest.mark.parametrize("status", [413, 500])
@pytest.mark.parametrize("body", [{"detail": "too big"}, "<html>error</html>"])
def test_wallet_adapter_preserves_checkstate_http_status(
    status: int, body: dict[str, str] | str
) -> None:
    from routstr.wallet import Wallet

    request = httpx.Request("POST", "https://mint.test/v1/checkstate")
    reply = (
        httpx.Response(status, request=request, json=body)
        if isinstance(body, dict)
        else httpx.Response(status, request=request, text=body)
    )
    with pytest.raises(httpx.HTTPStatusError) as error:
        Wallet.raise_on_error_request(reply)
    assert error.value.response is reply


@pytest.mark.asyncio
async def test_default_batch_fits_real_sdk_model() -> None:
    from cashu.core.models import PostCheckStateRequest

    limit = PostCheckStateRequest.model_json_schema()["properties"]["Ys"]["maxItems"]
    ps = [
        Proof(id="00", amount=1, secret=f"sdk-{i}", C="02" + "00" * 32)
        for i in range(limit + 1)
    ]
    sizes: list[int] = []

    def check(batch: list[Proof]) -> SimpleNamespace:
        payload = PostCheckStateRequest(Ys=[p.Y for p in batch])
        sizes.append(len(payload.Ys))
        return response(batch)

    w = wallet(check)
    assert await filter_unspent_proofs(ps, w) == ps
    assert sizes == [limit, 1]


@pytest.mark.asyncio
async def test_scan_deadline_opens_cooldown_for_next_guarded_scan() -> None:
    from routstr.mint import MintCooldownError

    async def check(batch: list[Proof]) -> None:
        await asyncio.Event().wait()

    w = wallet(check)
    with patch.object(checkstate, "_SCAN_TIMEOUT_SECONDS", 0.01):
        async with fail_fast_mint_operations():
            with pytest.raises(TimeoutError):
                await filter_unspent_proofs(proofs(1), w)
            with pytest.raises(MintCooldownError):
                await filter_unspent_proofs(proofs(1), w)
    assert w.check_proof_state.await_count == 1
    assert MintRateGuard.get(w.url).cooldown_reason() == "transport"


@pytest.mark.asyncio
async def test_external_cancellation_does_not_open_cooldown() -> None:
    started = asyncio.Event()

    async def check(batch: list[Proof]) -> None:
        started.set()
        await asyncio.Event().wait()

    w = wallet(check)
    task = asyncio.create_task(filter_unspent_proofs(proofs(1), w))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert MintRateGuard.get(w.url).cooldown_remaining() == 0


@pytest.mark.asyncio
async def test_scan_deadline_preserves_longer_rate_limit_cooldown() -> None:
    w = wallet(response)
    guard = MintRateGuard.get(w.url)
    guard.apply_rate_limit_cooldown(120)
    until = guard._cooldown_until
    with patch.object(checkstate, "_SCAN_TIMEOUT_SECONDS", 0.01):
        with pytest.raises(TimeoutError):
            await filter_unspent_proofs(proofs(1), w)
    assert guard._cooldown_until == until
    assert guard.cooldown_reason() == "rate_limited"
    w.check_proof_state.assert_not_awaited()
