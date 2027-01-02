# Changelog

## Unreleased

- Bill the reasoning tokens of xAI's Grok models on `/v1/chat/completions` and
  `/v1/responses`. xAI reports them outside the completion count, so only the
  visible answer was charged.
- SQLite nodes keep selling after an update, a rollback and another update. The
  second update failed to start or skipped the migrations it still needed. A
  rolled back version now leaves the newer database mark alone, and a migration
  that ran before, or only in part, is repeated without touching what exists.
  A database that cannot be completed refuses to start and says what to do. Each
  migration is applied completely or not at all, and processes starting at the
  same moment migrate one after the other (a `.migrate.lock` file appears next
  to the database).
- Keep parallel tool calls apart in translated `/v1/messages` streams. Calls that
  arrived together were merged into one `tool_use` block with unparseable input.
- Return Venice's web search sources on `/v1/messages` as
  `web_search_tool_result` blocks, and always search when `web_search` is the
  only tool or is named in `tool_choice`. Routes where the search tool would be
  dropped now answer `400 UNSUPPORTED_WEB_SEARCH` instead of inventing results.
- Fix `/v1/responses` on Azure upstreams. The node called
  `/openai/deployments/<deployment>/responses`, a route Azure does not document,
  and an upstream that did answer it was never billed for API-key requests. The
  node now calls `/openai/v1/responses` with the deployment name as `model`, and
  bills by the endpoint the client called. This route takes no dated API version,
  so a provider's configured API version still applies to chat completions and
  embeddings but no longer to Responses.
- Security: a top-up token from an untrusted mint could name a keyset id of a
  trusted mint and release refund proofs already handed out, so a later refund
  paid another user with spent ecash. Untrusted mints now get a throwaway wallet
  with its own seed, deleted when the operation ends. What a refund to such a
  mint needs is journaled in `cashu_swaps.mint_outputs` (new column) before the
  payment, so it survives a crash. Refunds in progress during the upgrade finish
  without giving the trusted wallet's seed to the foreign wallet. Unused fee
  reserve of a top-up whose melt answer was lost is now recovered as well.
- Keep the node responsive while it refunds or pays an invoice from a wallet with
  many small coins. Choosing coins sorted the whole wallet again for each coin
  picked, which froze every request for seconds to tens of seconds. Coins the
  mint reports as spent are now moved to the wallet's `proofs_used` table instead
  of staying in `proofs` as reserved. Rows that earlier versions reserved this way
  stay. Only the recovery of an interrupted swap or invoice still loads them.
- Enforce and credit `max_completion_tokens` on chat upstreams that read only
  `max_tokens` (Together, generic, DeepSeek, Ollama and others). The cap used to
  be forwarded under a name they may ignore, so the node held the model's whole
  completion envelope. It is now sent as `max_tokens`, and the hold covers the
  prompt plus the capped completion. OpenAI reasoning models keep the original
  field, and a model that rejects `max_tokens` gets it back on a retry and from
  then on.
- Recover the change of a Lightning payout or invoice payment that settles after
  the melt request timed out, was dropped or was answered with `pending`. The
  node now records the melt's change outputs in `melt_change_outputs` (new table)
  before it sends the melt, restores the change from the mint once the quote is
  paid, and retries every five minutes. Change lost before this update is not
  recovered. The mint must support restore (NUT-09).
- Try the next eligible provider when an upstream returns HTTP 402. A caller's
  own insufficient balance still stops the request.
- Book what a platform fee payout paid instead of what it meant to pay. One melt
  takes at most 1,000 coins, so a wallet of many small coins sent part of the fee
  while all of it was booked as paid. The part that was not sent now stays owed
  and goes out in later rounds. The payout also asks only for what 1,000 coins
  cover, so a Lightning address that limits invoice requests no longer blocks it.
  Amounts booked too high by earlier versions are not corrected.
- Reserve the whole platform fee still owed, accrued plus any payout awaiting
  reconciliation, when sizing the operator payout, and count it against the
  global owner bound for every mint, not only the primary mint's. A payout
  from a secondary mint could otherwise shrink the global surplus the capped
  fee payout draws on, and a fee melt restored as unpaid found its surplus
  already paid out. The fee payout itself does not reserve its own amount. The
  fee owed stays held until the primary mint's own surplus can pay it, and
  while a fee melt awaits reconciliation the operator payout may be held back
  by up to that amount.
- Bill `service_tier` at the serving provider's price. `priority` was forwarded
  and charged at the standard rate when the upstream reported no cost. The hold
  now covers the forwarded tier, settlement uses the tier the upstream served,
  and a `priority` without a known price is not forwarded. A premium tier the
  node did not forward (for example an Azure deployment set to `priority`) is
  billed at the standard rate and logged once per provider and model. An upstream
  not known to offer `priority` is billed at the standard rate unless it reports
  the tier.
- Bill long-context requests at the provider's long-context rate on direct
  Anthropic, Gemini, OpenAI, Azure and xAI upstreams. Once total prompt tokens
  (`input + cache_read + cache_write`) cross a model's threshold (100k, 128k,
  200k or 272k), those providers move prompt, completion and cache tokens onto
  a higher rate table, and the node used to keep billing the base rate, an
  undercharge of 33–50%. Tiers come from the published schedules or from
  LiteLLM's `*_above_<N>k_tokens` entries, are scaled by the provider fee, and
  appear in `/v1/models` as `pricing_tiers` / `sats_pricing_tiers` only on
  tiered models. The reservation gate is deliberately unchanged: clients such
  as the TS SDK mirror it and cap deposits at `max_cost`, so the tier applies at
  settlement, where an overrun is already clamped to the caller's unreserved
  balance.
- Let a Lightning top-up use any trusted mint. The invoice is requested from
  the key's own mint first, then from the other configured mints, so a key
  whose mint is down, rate-limited or has bolt11 minting disabled can still be
  topped up. The key keeps its refund mint, as it already did for a Cashu
  top-up from another trusted mint; payouts stay bounded by both the per-mint
  and the total user liability. Invoice creation (top-up and new key) now also
  falls back past a mint that rejects the quote (a mint error response, an
  HTTP error status, or no sat keyset); a local wallet error (e.g. a locked
  wallet DB) is raised without fallback. When every mint fails, the error is
  503 `lightning_mint_unreachable` if any mint was unreachable, rate-limited or
  cooling down, whatever the mint order; otherwise the last mint's error.
  Known behaviour: a key funded across mints (refund mint A, fallback top-up
  on B) refunds only once one trusted mint holds its full balance. Until then
  refund returns 503 `refund_liquidity_unavailable` with `Retry-After` and the
  balance is restored. The admin per-mint owner balance also shows A negative
  and B positive by the moved amount; withdrawable balance and payouts are
  unaffected because they are bounded by total liability.
- Credit `max_completion_tokens` when a chat request is routed to Gemini. The
  compat surface applies it exactly like `max_tokens`, but
  `reads_max_completion_tokens` was never declared, so a client sending only the
  modern spelling was held the model's whole completion envelope: ~30k sats per
  `gemini-4-neon` request, against ~50 sats actually billed.
- Answer "did my top-up land?" from the ledger instead of leaving the client to
  guess. A deposit whose response is lost is the one case a client cannot
  resolve on its own: retrying risks a double charge, and the mint's "already
  spent" cannot be told apart from "never credited". New
  `POST /v1/balance/topup/status` (alias `/v1/wallet/topup/status`, matching the
  deprecated deposit path) reports `credited` with the key, amount and time the
  deposit actually recorded; `pending`/`ambiguous` while the node holds a
  matching operation without a receipt; and `not_seen` for a miss. It is
  read-only — no redemption, no balance change, no ledger write, no mint call —
  and scoped to the presented credential, so a token cannot read another key's
  deposits. `not_seen` is documented as "no record for this key now", never as
  evidence that a token is unspent.
- Give a deposit's ledger row a deterministic primary key,
  `sha256("apikey-in\0" + token)`, assigned inside the same transaction that
  moves the balance. Deposits recorded before this change carry a random id and
  answer `not_seen`; matching them by token would scan the unindexed ledger.
  The status lookup becomes a primary-key read, and the existing
  duplicate-write guard in that transaction now also makes "one receipt per
  deposit" a database invariant rather than a convention.
- Replay a deposit instead of failing it. `POST /topup` for a token this key
  already deposited returns the original `msats` from the ledger, and for a
  foreign-mint deposit the stored `change_token` too, re-read from the journal
  row. Previously a retry hit the mint as already spent, so a client that lost
  the response could not distinguish a lost receipt from a lost deposit, and
  change the node was holding became unreachable. Another key replaying the same
  token is still refused, and an unanswerable lookup falls back to the previous
  behaviour rather than blocking a first deposit.
- Make the periodic routing-map rebuild configurable. It was a hardcoded 60s
  loop started unconditionally, so setting `MODELS_REFRESH_INTERVAL_SECONDS=0`
  to pause model refresh still left every worker rebuilding the full mapping
  table once a minute — a provider/model `selectinload` plus a cost ranking over
  the whole catalog, for data that changes rarely. Add
  `MODEL_MAPS_REFRESH_INTERVAL_SECONDS` (default `60`, unchanged behaviour) and
  `ENABLE_MODEL_MAPS_REFRESH`; both are re-read every iteration, so pausing and
  resuming take effect without a restart. Wire up `ENABLE_MODELS_REFRESH`, which
  was defined but read nowhere, as the kill switch for fetching upstream model
  catalogs.
- Keep the accrued platform fee out of the primary mint's operator payout.
  Both payouts draw on the same owner surplus, so the operator loop could
  drain it every cycle and leave the capped fee payout held indefinitely.
- Cap the periodic platform-fee payout at the primary mint's conservative
  owner surplus, the same bound the operator payout path already uses. The dev
  cut can no longer melt proofs that back user balances and drive a mint's
  owner balance negative; anything the surplus does not cover stays accrued
  and is retried later.
- Add canonical HTTP 402 payment errors with numeric millisatoshi requirements,
  spendable balance, shortfall, and reservation pricing audit trails. Preserve
  `detail.error`, X-Cashu legacy fields, and the concurrent balance alias.
  Pricing and reservation behavior are unchanged; completion/context clamping
  remains a separate proposal.
