# Discovery

Routstr uses **Nostr** as a decentralized directory for service discovery. Your node announces its presence, models, and pricing on Nostr relays, allowing clients to find you without a central server.

---

## How It Works

1. **Provider Advertisement (Kind 38421)**: Your node periodically publishes an event with its URL, models, and pricing
2. **Client Discovery**: Clients query relays for these events to find suitable providers

### When announcements are published

Your node publishes an advertisement as soon as it has both a **Nsec** and at least one
reachable endpoint (a public `HTTP_URL`, an `.onion` address, or a `FIPS_URL`). Saving the Nsec in the
dashboard is enough — the announcement follows within a minute, and **no restart is
required**. After the first publish it re-announces every 24 hours, and immediately
whenever the Nsec, endpoints, mints or relays change.

A node that has no Nsec yet simply waits, and starts announcing the moment one is
configured. Note that `HTTP_URL` defaults to `http://localhost:8000`, which is not a
reachable endpoint: a node with the default value and no onion or FIPS address has nothing to
advertise and will not publish until one is set.

### Automatic identity (no manual nsec)

Setting `AUTO_GENERATE_NSEC=true` makes the node create its own Nostr identity on
first boot when none is configured — no dashboard step required. Both bundled
stacks enable this by default (`compose.yml` and `compose.node.yml`), so a fresh
node starts announcing as soon as it has a reachable endpoint: the Tor service
supplies one for `compose.yml`, and a public `HTTP_URL` (behind your reverse
proxy) supplies one for `compose.node.yml`. With neither, the generated identity
simply waits — nothing is published.

Only the generated `npub` is logged at startup; the `nsec` is stored encrypted at
rest and never printed. Retrieve it when you need to back it up with
`docker compose exec routstr /.venv/bin/python scripts/reveal_nsec.py` (add
`-f compose.node.yml` on the private stack). It is the node's
identity: back up the database and the master key together. A node that already has
an identity — a provided `NSEC` seed or an nsec saved in the dashboard — is never
regenerated, and an identity you intentionally clear in the dashboard stays cleared.

---

## Configuration

Configure discovery in **Dashboard** → **Settings** → **Nostr**.

### Required Settings

| Field | Description |
|-------|-------------|
| **Npub** | Your node's public identity (clients use this to verify your node) |
| **Nsec** | Your node's private key (used to sign advertisements) |
| **Relays** | Where to publish your announcements |

These can be set by hand, or skipped entirely by letting the node generate its own
identity with `AUTO_GENERATE_NSEC=true` (see above).

### Default Relays

If not configured, Routstr publishes to and reads from:

- `wss://relay.damus.io`
- `wss://relay.routstr.com`
- `wss://nos.lol`

A relay belongs in this list only while it completes reads: one relay that
never sends `EOSE` makes provider-id lookup fail and pauses stats publication.

---

## Enclava deployment handoff (optional)

Deploying on Enclava at all — account, CLI, image, enclave, verification — is
covered in [Run a node in a confidential enclave](enclava.md). This section is
only the listing contract.

For each configured origin the node signs two tags in **its own** kind 38421:

```text
["attestation", "enclava-tee", origin]
["enclava-node-v1", origin, organization_id, application_id, org_keyring_sha256]
```

The first tag advertises the capability; the second is the operator's
attribution claim for that origin. `v1` versions this tag's schema; it is not
the retired v1 kind-8428 release record described in
[the release format](enclava-release.md).

Clients consume the tuple. The Routstr SDK requires exactly one 5-element
`enclava-node-v1` tag for the selected origin, validates the org/app UUIDs and
keyring fingerprint, and rejects the listing (the TEE pin fails closed) if the
tuple is missing, duplicated, has extra elements, or carries non-canonical
values. The three values become the expected org/app identity and
`trusted_org_keyring_sha256` in the verifier policy for the digest the enclave
attests (SDK: `EnclavaRelease.verifyEnclavaListing`,
`EnclavaIdentityPolicy.buildEnclavaPolicyForDigest`).

The tuple authorizes nothing on its own. The listing **does not name or select
a release or release signer**; the client must independently verify a
[Routstr team release](enclava-release.md) matching the running image and
verify the fresh channel-bound evidence against both the approved release and
the operator's claim. No per-node team signature is needed. Changing the tuple
changes the signed event, so the node republishes. A non-Enclava HTTP or onion
endpoint gets neither tag.

Deploy the intended `IMAGE` by digest. For the listing, use **your Enclava
deployment**, not image CI or a public Nostr listing. For an existing node,
inspect public observations with:

```sh
enclava describe "$ORIGIN" --json | jq '{organization_id:.platform.organization_id,
  application_id:.platform.application_id,
  org_keyring_sha256:.observed_anchors.org_keyring_sha256}'
```

Use the canonical origin you operate. Confirm the IDs against your Enclava
account/app and the fingerprint against your org keyring before publishing;
`describe` reports observations, not independent approval. For a new deployment,
if these values aren't available yet, deploy first, then deliver the listing
config once confirmed. Set `ORG_ID`, `APP_ID`, `KEYRING_SHA256` to the three
confirmed public values. No secret key or verifier policy goes in this file.

From the authenticated Enclava project containing `enclava.toml`:

```sh
set -eu
: "${IMAGE:?}" "${ORIGIN:?}" "${STORAGE_PASSWORD_FILE:?}"
: "${ORG_ID:?}" "${APP_ID:?}" "${KEYRING_SHA256:?}"
listing=$(mktemp)
trap 'rm -f "$listing"' EXIT
jq -cn --arg origin "$ORIGIN" \
  --arg org "$ORG_ID" --arg app "$APP_ID" --arg keyring "$KEYRING_SHA256" \
  '{origins:{($origin):{organization_id:$org,
     application_id:$app, org_keyring_sha256:$keyring}}}' > "$listing"
enclava deploy --no-input --image "$IMAGE" \
  --storage-password-file "$STORAGE_PASSWORD_FILE" \
  --set-file "ROUTSTR_ENCLAVA_LISTING=$listing"
```

`origins` maps each canonical public DNS HTTPS origin (no credentials, path,
trailing slash, or default port) to its own claims. IDs are lowercase hyphenated
UUIDs; the keyring fingerprint is 64 lowercase hex digits (no prefix). The
only top-level field is `origins`, and each entry requires exactly the three
fields shown above. **Migration:** replace the old build-scoped config with
the object above. Origin entries that are bare release IDs or include release
IDs/keys are rejected, not carried forward. Invalid entries or duplicate JSON
keys invalidate the entire mapping rather than signing a partial claim.

The node reads only the public `ROUTSTR_ENCLAVA_LISTING` file under
`/state/.enclava/config`. It never fetches an advertised URL or substitutes
values for the operator. The worker polls for config delivered after boot and
signs changes automatically — **no node restart, and no manual event editing**
(the platform's config store applies a key at the workload's next boot, so allow
one boot cycle for a value delivered to a running app). An
unchanged node identity config can be reused when the image changes, so this is
a first-deploy step, not a per-deploy one. Missing/invalid config produces no new
Enclava claims — and because the invalid mapping is treated as empty, the next
announcement omits both tags, so an edit that fails validation retracts a live
claim rather than leaving it in place.
To stop claiming TEE
for a node that will still be advertised, deploy `origins:{}` with a regular
HTTP/onion endpoint configured. As with any ordinary node, if no endpoints
remain the publisher idles; it does not erase previously cached relay events.

Only the node signs 38421. Clients must independently verify the release
signature, approved policy and fresh channel-bound evidence before using a
route that requires TEE. Ordinary nodes need none of this configuration.

---

## Advertisement Format

Your node publishes events like:

```json
{
  "kind": 38421,
  "content": {
    "name": "My Routstr Node",
    "description": "Fast GPT-4 access via Lightning",
    "endpoints": {
      "http": "https://api.mynode.com",
      "onion": "http://xyz...onion"
    },
    "models": ["gpt-4", "claude-3-opus"],
    "pricing": { ... }
  },
  "tags": [
    ["d", "routstr-provider"],
    ["g", "US"]
  ]
}
```

---

## Tor Integration

If you're running with Tor (see [Tor Support](tor.md)), your `.onion` address is automatically included in announcements. This allows clients to connect anonymously.

## FIPS Integration

If your node is reachable over a FIPS mesh, set `FIPS_URL` (or **FIPS URL** in the
dashboard) to its `.fips` name, including the port: `http://<npub>.fips:8080`. It is
announced next to your HTTP and onion endpoints. Loopback and private addresses are not
announced. Clients without FIPS cannot use this address, so keep a public `HTTP_URL` or
an onion address if you want to be reachable by everyone.

---

## Verify Your Announcements

Check if your node is broadcasting:

1. Copy your `Npub`
2. Search on [Nostr.band](https://nostr.band) or [Primal](https://primal.net)
3. Look for Kind 38421 events

---

## Generating Keys

If you don't have a Nostr identity:

1. Use any Nostr client (e.g., [Primal](https://primal.net), [Damus](https://damus.io))
2. Create an account
3. Export your keys (npub and nsec)
4. Enter them in the dashboard

Or generate keys programmatically:

```python
from nostr_sdk import Keys

keys = Keys.generate()
print(f"npub: {keys.public_key().to_bech32()}")
print(f"nsec: {keys.secret_key().to_bech32()}")
```
