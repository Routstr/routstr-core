"""Read-only answer to "did this node credit this deposit, and to which key?".

A client that loses the connection while ``POST /v1/balance/topup`` is in
flight cannot tell three outcomes apart: the node never saw the request, the
node credited the key and the response was lost, or the node redeemed the
token and then failed to credit it. The node's ledger already holds the answer
for the second — the balance write and its ``cashu_transactions`` row commit in
one transaction — so this module exposes it without touching proofs, balances,
or ledger state, and without a single network call.

Two rules shape what it may claim:

* **Only the ledger's positive evidence is reported.** ``credited`` comes from
  an ``in`` row that names the caller's key. Everything else falls short of a
  receipt and is reported as ``pending``, ``ambiguous`` or ``not_seen``.
* **A miss proves nothing.** ``not_seen`` says "no record visible for this key
  now". It is not evidence that nothing was dispatched, that the token is
  unspent, or that no deposit was credited to a different key.

Identity is the exact serialized token the client submitted, trimmed the way
``POST /v1/balance/topup`` trims it, so a replay of the same string finds the
same row. Equivalent re-encodings of one proof set are a different identity by
design for this release: matching them would need one versioned canonical form
shared by every ledger and swap write, and querying a raw-token hash with a
proof-set hash would silently miss.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from sqlmodel import col, select

from .core import db, get_logger

logger = get_logger(__name__)

CREDITED = "credited"
PENDING = "pending"
AMBIGUOUS = "ambiguous"
NOT_SEEN = "not_seen"

# A matching journal row with no receipt yet. ``melting`` has not dispatched the
# melt; the rest have money in flight or minted but unclaimed. All of them mean
# "keep the recovery state, ask again", never "deposit again".
SWAP_STATUS_ANSWERS = {
    "melting": PENDING,
    "melted": PENDING,
    "minted": PENDING,
    "issued": PENDING,
    # Dispatched, outcome unknown: the Lightning payment may still land.
    "ambiguous": AMBIGUOUS,
    # The journal records "failed" for an already-spent token and for a swap
    # whose destination funds were minted but whose key vanished, as well as for
    # clean refusals. The name is a worker's verdict, not a receipt, so it is
    # not a licence to retry. Rows for clean refusals drop their ``token_hash``
    # and never reach this lookup at all.
    "failed": AMBIGUOUS,
}


def normalize_token(token: str) -> str:
    """The exact string ``POST /v1/balance/topup`` stores, minus whitespace."""
    return token.replace("\n", "").replace("\r", "").replace("\t", "")


def deposit_row_id(token: str) -> str:
    """Deterministic primary key of the ledger row for one deposit.

    Deliberately *not* the ``sha256("in\0" + token)`` that
    ``db.store_cashu_transaction_with_retry`` derives for X-Cashu payment rows.
    Sharing that id space would let one token collide across the two: a token
    that was first presented as an X-Cashu payment and then offered as a
    top-up would fail its insert as a duplicate instead of being judged on its
    merits. A distinct prefix keeps the two journals addressable separately,
    and ``source == "apikey"`` keeps their lookups apart.
    """
    return hashlib.sha256(f"apikey-in\0{token}".encode()).hexdigest()


@dataclass(frozen=True)
class TopupStatus:
    status: str
    # Set only when ``status`` is ``credited``.
    api_key: str | None = None
    credited_msats: int | None = None
    credited_at: int | None = None

    def as_payload(self) -> dict[str, str | int | None]:
        payload: dict[str, str | int | None] = {"status": self.status}
        if self.status == CREDITED:
            payload.update(
                api_key=self.api_key,
                credited_msats=self.credited_msats,
                credited_at=self.credited_at,
            )
        return payload


def _msats(amount: int, unit: str) -> int:
    return amount * 1000 if unit == "sat" else amount


def _is_deposit_row(row: db.CashuTransaction, token: str) -> bool:
    return row.type == "in" and row.source == "apikey" and row.token == token


async def credited_row_for_token(
    session: db.AsyncSession, token: str
) -> db.CashuTransaction | None:
    """The ``in`` row for this exact deposit, read through ``session``.

    Found by primary key when the row was written with the deterministic id,
    and by token otherwise, so a node that predates this change still answers
    for the deposits it did record. ``source == "apikey"`` keeps the X-Cashu
    payment rows out; they follow a separate settlement lifecycle.
    """
    row = await session.get(db.CashuTransaction, deposit_row_id(token))
    if row is not None and _is_deposit_row(row, token):
        return row
    result = await session.exec(
        select(db.CashuTransaction)
        .where(col(db.CashuTransaction.type) == "in")
        .where(col(db.CashuTransaction.source) == "apikey")
        .where(col(db.CashuTransaction.token) == token)
        .order_by(col(db.CashuTransaction.created_at).desc())
        .limit(1)
    )
    return result.first()


async def _credited_row(token: str) -> db.CashuTransaction | None:
    async with db.create_session() as session:
        return await credited_row_for_token(session, token)


async def _swap_row(token: str) -> db.CashuSwap | None:
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    async with db.create_session() as session:
        result = await session.exec(
            select(db.CashuSwap)
            .where(col(db.CashuSwap.direction) == "in")
            .where(col(db.CashuSwap.token_hash) == token_hash)
            .order_by(col(db.CashuSwap.created_at).desc())
            .limit(1)
        )
        return result.first()


async def lookup_topup_status(cashu_token: str, requester_key_hash: str) -> TopupStatus:
    """Answer whether this node credited this deposit, and to whom.

    ``requester_key_hash`` is the hash of the API key the caller authenticated
    with. It scopes both branches, so a token cannot be used to read another
    key's history: a deposit credited elsewhere answers ``not_seen``, the same
    answer a caller with no record at all gets.
    """
    token = normalize_token(cashu_token)

    credited = await _credited_row(token)
    if credited is not None:
        if credited.api_key_hashed_key != requester_key_hash:
            logger.warning(
                "Top-up status asked for a deposit credited to another key",
                extra={
                    "ledger_row": credited.id,
                    "deposit_key_hash": (credited.api_key_hashed_key or "")[:8],
                    "requester_key_hash": requester_key_hash[:8],
                },
            )
            return TopupStatus(status=NOT_SEEN)
        return TopupStatus(
            status=CREDITED,
            api_key="sk-" + credited.api_key_hashed_key,
            credited_msats=_msats(credited.amount, credited.unit),
            credited_at=credited.created_at,
        )

    swap = await _swap_row(token)
    if swap is None or swap.api_key_hashed_key != requester_key_hash:
        return TopupStatus(status=NOT_SEEN)

    if swap.status == "credited":
        # ``_finish_swap_in`` marks the swap credited in the same transaction as
        # the balance write, so the credit row above is the evidence. Reaching
        # here means the two disagree; leave it to reconciliation.
        logger.error(
            "Cross-mint swap claims a credit its ledger row does not show",
            extra={"swap_id": swap.id, "requester_key_hash": requester_key_hash[:8]},
        )
        return TopupStatus(status=AMBIGUOUS)

    return TopupStatus(status=SWAP_STATUS_ANSWERS.get(swap.status, AMBIGUOUS))
