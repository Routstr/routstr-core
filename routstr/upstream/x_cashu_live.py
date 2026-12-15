"""Opt-in per-request Cashu settlement after live upstream SSE output."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import httpx

from ..core import get_logger
from ..core.exceptions import UpstreamError
from ..core.terminal_outcomes import cashu_retained_msats, mark_terminal_outcome_unknown
from ..payment import x_cashu_settlement
from ..payment.usage import usage_field_presence
from .messages_dispatch import compute_refund
from .stream_ownership import (
    ClosingStreamingResponse,
    FinalizingAsyncIterator,
    PersistentStreamFinalizer,
    close_upstream_exchange,
)
from .terminal_outcome_tracking import (
    TerminalOutcomeState,
    observe_terminal_sse_bytes,
    record_x_cashu_terminal_outcome,
    terminal_outcome_context,
)

if TYPE_CHECKING:
    from ..payment.models import Model
    from .base import _XCashuRefund
    from .stream_timeout import GuardedStream

logger = get_logger(__name__)
REFUND_HEADER = "x-routstr-refund"
REFUND_EVENT = b"routstr.refund"


class LiveXCashuResponse(ClosingStreamingResponse):
    """Own the pending payment and HTTP exchange from handoff through close."""

    body_iterator: FinalizingAsyncIterator

    def __init__(
        self,
        stream: GuardedStream,
        response: httpx.Response,
        client: httpx.AsyncClient,
        refund: _XCashuRefund,
        request_id: str,
        amount: int,
        unit: str,
        mint: str | None,
        model: Model,
        max_cost: int,
    ) -> None:
        self._usage = TerminalOutcomeState()
        self._refund = refund
        self._request_id = request_id
        self._amount = amount
        self._unit = unit
        self._mint = mint
        self._model = model
        self._max_cost = max_cost
        self._error: str | None = None
        self._change = amount
        self._charged_msats: int | None = None

        async def finalize() -> None:
            # The bounded stream finalizer may time out waiting for the wallet.
            # Keep settlement registered for shutdown even in that case.
            try:
                await asyncio.shield(
                    x_cashu_settlement.run_to_completion(self._settle())
                )
            finally:
                await close_upstream_exchange(response, client)

        finalizer = PersistentStreamFinalizer(finalize)
        super().__init__(
            self._events(stream, finalizer),
            finalizer=finalizer,
            media_type="text/event-stream",
            headers={
                REFUND_HEADER: "sse",
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
            },
        )
        x_cashu_settlement.stream_started(request_id)

    async def _events(
        self, stream: GuardedStream, finalizer: PersistentStreamFinalizer
    ) -> AsyncIterator[bytes]:
        try:
            # The guard yields one complete data event at a time (except for
            # an unterminated tail). Never promote a truncated tail to usage.
            async for event in stream:
                if not event.endswith(b"\n\n"):
                    self._error = "upstream_interrupted"
                    break
                # Only this node can issue the settlement event, including
                # when the upstream is another Routstr node.
                if any(
                    line.startswith(b"event:") and line[6:].strip() == REFUND_EVENT
                    for line in event.removeprefix(b"\xef\xbb\xbf").splitlines()
                ):
                    continue
                observe_terminal_sse_bytes(self._usage, bytearray(), event)
                yield event
            if stream.timed_out:
                self._error = "upstream_interrupted"
        except Exception as exc:
            self._error = "upstream_interrupted"
            logger.warning(
                "Live X-Cashu stream interrupted",
                extra={
                    "request_id": self._request_id,
                    "error_type": type(exc).__name__,
                },
            )

        await finalizer.run()
        receipt = {
            "request_id": self._request_id,
            "unit": self._unit,
            "charged_msats": self._charged_msats,
            "refund_amount": self._change,
            "refund_token": self._refund.token,
            "error": self._error,
        }
        yield (
            b"event: "
            + REFUND_EVENT
            + b"\ndata: "
            + json.dumps(receipt).encode()
            + b"\n\n"
        )

    async def _settle(self) -> None:
        try:
            await self._settle_usage()
        finally:
            x_cashu_settlement.stream_finished(self._request_id)

    async def _settle_usage(self) -> None:
        context = terminal_outcome_context(self._request_id, self._model)
        usage = self._usage.usage
        cost = None
        # Bill only provider-reported counts. In particular, do not synthesize
        # missing output on disconnect or substitute a reservation ceiling.
        if "reported" in usage_field_presence(usage).sources_dict().values():
            try:
                cost = await self._refund.provider.get_x_cashu_cost(
                    {"model": self._model.id, "usage": usage},
                    self._max_cost,
                    self._model,
                )
                if cost is not None:
                    self._change = max(
                        0,
                        compute_refund(
                            self._amount, self._unit, max(0, cost.total_msats)
                        ),
                    )
            except Exception:
                logger.exception(
                    "Unpriced live X-Cashu usage; refunding payment",
                    extra={"request_id": self._request_id},
                )
                self._error = "pricing_failed"

        if self._change:
            try:
                await self._refund.send(
                    self._change, self._unit, self._mint, request_id=self._request_id
                )
            except Exception:
                # A token may exist even when its ledger write failed. Return
                # it if possible, never try a second mint or a full refund.
                self._error = "refund_failed"
        elif not await self._refund.settle(self._request_id):
            self._error = "payment_settlement_failed"

        if self._error in ("refund_failed", "payment_settlement_failed"):
            mark_terminal_outcome_unknown(context, "Live X-Cashu settlement failed")
            return
        self._charged_msats = cashu_retained_msats(
            self._amount, self._unit, self._change
        )
        record_x_cashu_terminal_outcome(
            context,
            cost,
            amount=self._amount,
            unit=self._unit,
            refund_amount=self._change,
            usage=usage,
        )


async def open_live_x_cashu_response(
    response: httpx.Response,
    client: httpx.AsyncClient,
    refund: _XCashuRefund,
    *,
    request_id: str,
    amount: int,
    unit: str,
    mint: str | None,
    model: Model,
    max_cost: int,
) -> LiveXCashuResponse:
    if (
        response.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "text/event-stream"
    ):
        raise UpstreamError("Live X-Cashu requires an upstream SSE response")
    stream = await refund.provider._guard_stream(response, model, sse=True)
    return LiveXCashuResponse(
        stream,
        response,
        client,
        refund,
        request_id,
        amount,
        unit,
        mint,
        model,
        max_cost,
    )
