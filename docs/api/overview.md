# API Reference Overview

Routstr Core provides a complete OpenAI-compatible API with additional endpoints for payment management. This reference covers all available endpoints, authentication methods, and response formats.

## Base URL

Choose a node from the [provider directory](https://routstr.com/providers). The
OpenAI-compatible base URL is the node's URL with `/v1` appended:

```text
https://provider.example/v1
```

`https://provider.example` is a placeholder; replace it with your chosen node's URL.
Check `/v1/models` before sending payment. Other APIs can use different prefixes, such as
`/v2/lightning/invoice`.

## Authentication

Routstr uses API keys for authentication. Include your key in the Authorization header:

```bash
Authorization: Bearer sk-...
```

### API Key Format

- Prefix: `sk-`
- Length: 32 characters
- Example: `sk-1a2b3c4d5e6f7g8h9i0j1k2l3m4n5o6p`

### Cashu Tokens as Authentication

You can also use a Cashu eCash token directly in the `Authorization` header. The server hashes the token internally; this hash represents your API key identity and carries the token's balance.

```bash
Authorization: Bearer cashuAeyJ0b2tlbiI6W3...
```

## Content Types

### Request

- **Required**: `Content-Type: application/json`
- **Encoding**: UTF-8
- **Maximum Size**: 10MB (configurable)

### Response

- **Type**: `application/json` or `text/event-stream` (for streaming)
- **Encoding**: UTF-8
- **Compression**: gzip (if accepted)

## Rate Limiting

Rate limits are applied per API key:

- **Requests**: 1000 per minute
- **Tokens**: 1,000,000 per hour
- **Concurrent**: 10 simultaneous requests

Rate limit headers:

```
X-RateLimit-Limit: 1000
X-RateLimit-Remaining: 999
X-RateLimit-Reset: 1640995200
```

## Error Responses

All errors follow a consistent format:

```json
{
  "error": {
    "type": "insufficient_balance",
    "message": "Insufficient balance for request",
    "code": "payment_required",
    "details": {
      "required": 154,
      "available": 100
    }
  }
}
```

### Error Types

| Type | Status Code | Description |
|------|-------------|-------------|
| `invalid_request` | 400 | Malformed request |
| `authentication_failed` | 401 | Invalid or missing API key |
| `insufficient_balance` | 402 | Not enough balance |
| `forbidden` | 403 | Access denied |
| `not_found` | 404 | Resource not found |
| `rate_limit_exceeded` | 429 | Too many requests |
| `internal_error` | 500 | Server error |
| `upstream_error` | 424 | Upstream API error — the provider failed, this node is healthy. Carries `error.code = UPSTREAM_UNAVAILABLE`, the `X-Routstr-Error-Scope: upstream` header, and the provider's own status in `error.upstream_status`. Rate limits stay `429` + `UPSTREAM_RATE_LIMIT`. See [Error Handling](errors.md#upstream-attribution-424-failed-dependency) |

## Endpoint Categories

### AI/ML Endpoints

Standard OpenAI-compatible endpoints:

- **Models**: `/v1/models`
- **Model paths**: `/v1/models/paths`, `/v1/models/paths/model?model_id=...`
- **Responses**: `/v1/responses`
- **Chat Completions**: `/v1/chat/completions`
- **Embeddings**: `/v1/embeddings`
- **System One**: `/v1/systemone` (TypeSafe decision models)
- **Decisions**: `/v1/decisions` (OpenAI Decisions API)
- **Completions**: `/v1/completions` *(planned)*
- **Images**: `/v1/images/generations`, `/v1/images/edits`, `/v1/images/variations` (plus Venice's native `/v1/image/*` routes)
- **Audio**: `/v1/audio/transcriptions` *(planned)*

### Payment Endpoints

Routstr-specific payment management:

- **Balance**: `/v1/balance/*`
- **Node Info**: `/v1/info`

### Admin Endpoints

Protected administrative functions:

- **Dashboard**: `/admin/`
- **API Management**: `/admin/api/*`

## Request Headers

### Standard Headers

| Header | Required | Description |
|--------|----------|-------------|
| `Authorization` | Yes | Bearer token with API key |
| `Content-Type` | Yes | Must be `application/json` |
| `Accept` | No | Response format preference |
| `Accept-Encoding` | No | Compression support |
| `X-Request-ID` | No | Client-provided request ID |

### Custom Headers

| Header | Description |
|--------|-------------|
| `X-Cashu` | eCash token for per-request payment |

#### X-Cashu: Stateless Per-Request Payment

Instead of using `Authorization: Bearer sk-...`, you can send a Cashu token directly in the `X-Cashu` header. By default, the response includes any change in an `X-Cashu` header.

```bash
curl https://provider.example/v1/chat/completions \
  -H "X-Cashu: cashuA3s8jKx9..." \
  -H "Content-Type: application/json" \
  -d '{"model": "gpt-4o", "messages": [{"role": "user", "content": "Hello"}]}'
```

The response includes your change in the same header:
```
X-Cashu: cashuA7k2mNp4...
```

With the default header mode, even `"stream": true` waits for the entire
upstream response before sending the first byte. No session is needed.

#### Live X-Cashu streams

To receive incremental output, send **both** `X-Routstr-Refund: sse` and
`"stream": true` with the direct `X-Cashu` payment:

```bash
curl -N https://provider.example/v1/chat/completions \
  -H "X-Cashu: $PAYMENT_TOKEN" -H 'X-Routstr-Refund: sse' \
  -H 'Content-Type: application/json' \
  -d '{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"Hello"}]}'
```

This works on POST `/v1/chat/completions`, `/v1/responses`, and `/v1/messages`
with native Messages providers. Translated Messages (LiteLLM), EHBP, other
endpoints and non-streaming requests are not supported. An unsupported
opt-in is rejected before redemption. If the provider fails before handoff
or does not return `text/event-stream`, check the HTTP error and the ordinary
`X-Cashu` change header instead.

A live response confirms `X-Routstr-Refund: sse` and has **no change header**.
Upstream data events are forwarded as they complete, without adding costs
to the usage payload. The node may normalize line endings and omit comments.
Read the SSE stream **past** `[DONE]`, `response.completed`, `message_stop`,
or other native terminators. SDKs that stop there will miss the final event.
Save the token from this node's last `routstr.refund` event, for example:

```text
event: routstr.refund
data: {"request_id":"req-123","unit":"sat","charged_msats":2000,"refund_amount":18,"refund_token":"cashuA...","error":null}

```

`refund_amount` is change due in the payment unit (`sat` or `msat`).
`charged_msats` is the actual amount retained, including rounding up to a
whole sat for sat payments and capped at the payment. Exact payment still
gets a receipt with `refund_amount: 0` and `refund_token: null`. This event
settles payment, not inference success: handle native provider errors too.
`upstream_interrupted` means a detected transport failure, timeout or
truncated event. An unexpected pricing failure (`pricing_failed`) refunds
the payment. `refund_failed` or `payment_settlement_failed` means settlement
is uncertain (`charged_msats: null`); save any token present even then.

Disconnects stop consumption; the node does not replay the request. It bills
only usage reported in complete events it observed, including partial usage
such as Messages input tokens. It does not estimate missing usage or charge
the maximum instead. Without verifiable usage, change is the entire payment.
A crash before committing a charge can also leave a full refund for recovery.

**Issuance is not delivery.** Settlement continues on disconnect, but the
receipt may never arrive. Keep the original token private. If the receipt
or legacy change header is lost, send that token as `X-Cashu` to
[`POST /v1/balance/refund`](endpoints.md#refund-balance) to retrieve the
same stored change; never resend it as payment. Retry `425` after `Retry-After`.
Already swept change cannot be recovered there. An ambiguous mint or failed
ledger write can require operator help with the request ID; the node will
not blindly mint again. Treat receipts as bearer secrets, not log data.

## Response Headers

### Standard Headers

| Header | Description |
|--------|-------------|
| `Content-Type` | Response format |
| `Content-Length` | Response size |
| `X-Request-ID` | Unique request identifier |
| `X-Cashu` | Change token (when request used `X-Cashu` header) |

## Streaming Responses

For endpoints supporting streaming, responses use Server-Sent Events:

```
data: {"id":"chatcmpl-123","object":"chat.completion.chunk","created":1694268190,"model":"gpt-3.5-turbo","choices":[{"index":0,"delta":{"role":"assistant","content":"Hello"},"finish_reason":null}]}

data: {"id":"chatcmpl-123","object":"chat.completion.chunk","created":1694268190,"model":"gpt-3.5-turbo","choices":[{"index":0,"delta":{"content":" there"},"finish_reason":null}]}

data: [DONE]
```

## OpenAPI Specification

The complete OpenAPI 3.0 specification is available at:

```
GET /openapi.json
```

Interactive documentation:

```
GET /docs        # Swagger UI
GET /redoc       # ReDoc
```

## SDK Support

Routstr is compatible with official OpenAI SDKs:

### Python

```python
from openai import OpenAI

client = OpenAI(
    api_key="sk-...",
    base_url="https://your-node.com/v1"
)
```

### JavaScript/TypeScript

```javascript
import OpenAI from 'openai';

const openai = new OpenAI({
    apiKey: 'sk-...',
    baseURL: 'https://your-node.com/v1'
});
```

### cURL

```bash
curl https://your-node.com/v1/chat/completions \
  -H "Authorization: Bearer sk-..." \
  -H "Content-Type: application/json" \
  -d '{"model":"gpt-3.5-turbo","messages":[{"role":"user","content":"Hello"}]}'
```

## Webhook Support

Configure webhooks for events:

```json
POST /v1/webhooks
{
  "url": "https://your-app.com/webhook",
  "events": ["balance.low", "key.expired"],
  "secret": "whsec_your_secret"
}
```

Events are sent with signature verification:

```
X-Webhook-Signature: sha256=...
```

## API Versioning

- Current version: `v1`
- Version in URL path: `/v1/endpoint`

## Status Codes

| Code | Meaning |
|------|---------|
| 200 | Success |
| 201 | Created |
| 204 | No content |
| 400 | Bad request |
| 401 | Unauthorized |
| 402 | Payment required |
| 403 | Forbidden |
| 404 | Not found |
| 424 | Upstream provider failed (`X-Routstr-Error-Scope: upstream`) |
| 429 | Rate limited |
| 500 | Server error (no scope header) |
| 502 | Gateway failure |
| 503 | Service unavailable |

## CORS Support

CORS is enabled with configurable origins:

```
Access-Control-Allow-Origin: *
Access-Control-Allow-Methods: GET, POST, PUT, DELETE, OPTIONS
Access-Control-Allow-Headers: Authorization, Content-Type
Access-Control-Max-Age: 86400
```

## Compression

Responses are compressed with gzip when:

- Client sends `Accept-Encoding: gzip`
- Response is larger than 1KB
- Content type is compressible

## Batch Requests *(planned)*

Process multiple operations in one request. Coming soon.

## Node Info

Get node metadata:

```
GET /v1/info
```

Supported models and pricing are available at `/v1/models`. Upstream provider path discovery is available at `/v1/models/paths` and `/v1/models/paths/model?model_id=...`.

## Next Steps

- [Authentication](authentication.md) - Detailed auth guide
- [Endpoints](endpoints.md) - Complete endpoint reference
- [Errors](errors.md) - Error handling guide
- [Integration Guide](../client/integration.md) - Code examples
