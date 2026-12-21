# Enclava image release record (kind 8428)

Operators deploying a node should start with
[Run a node in a confidential enclave](enclava.md). This page is the record
format and its publication path.

An **8428** is the release team's signed statement that it released a specific
OCI image for Enclava. It is a regular (non-replaceable) Nostr event, with no
`d` tag. It is published independently of each node's signed 38421 listing.
Nodes do not configure, advertise or choose release IDs or release signers.
Clients verify the team signature independently and match the approved image to
the node's live evidence. A 38425 review need not change on upgrades.

## Wire format

`v2` is what the publishing path below emits; `v1` is retired and only
reachable with an explicit `--legacy-v1` for reproducing an old record.

The artifact `enclava-release-event.json` contains one standard signed Nostr
event (`kind: 8428`, `tags: []`). Its `content` is a JSON **string** whose
decoded object has these fields:

```json
{
  "schema": "routstr.enclava-image-release.v2",
  "scheme": "enclava-tee",
  "image": "ghcr.io/routstr/core@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "image_digest": "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "platform": {
    "measurement": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    "runtime_class": "enclava.genoa",
    "platform_release_version": "0.1.22",
    "attestation_proxy_digest": "sha256:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
    "caddy_digest": "sha256:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
    "policy_signing_pubkey": "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
    "provenance_builder_id": "https://github.com/Routstr/routstr-core/actions/runs/123456789/attempts/2"
  },
  "not_after": 1790000000
}
```

`platform` is mandatory and `not_after` is optional (integer Unix seconds).
Unknown release fields are refused; a verifier policy or deployment pin does
not belong in this record. `platform` is composed from one local observation of
a deployment running that image (see below); a record that omits a field, adds
an unknown one, or carries a malformed value is refused before signing. The
retired `v1` record is the same object without `platform` or `not_after`.

`image` is the exact qualified OCI reference, not a mutable tag or Git SHA.
`image_digest` is the same build output digest (lowercase hex). Consumers must
verify the event ID and signature, require the independently pinned release
pubkey, check kind/schema/scheme, and require the image and digest to agree
with the expected repository and deployment input. The public key in an
untrusted listing or downloaded artifact is not a trust anchor.

**Not a deployment approval.** Neither format contains a hostname, deployment
ID, TLS key or universal verifier policy, and neither asserts the image is
running, authorizes payment, or replaces validation of cosign provenance. The
v2 `platform` profile is a property of the built image and its deployment
platform, identical for every node running it; it is not a claim about a
specific node. Node org/app identity is signed separately by the operator in its
own listing and is attribution, not an endorsement. A TEE-required client still
needs live evidence bound to the connection that will carry the request.

## Publishing a release

One command, run by whoever holds the release key, on a machine that already
has the platform CLI and its login:

```sh
python scripts/enclava_release.py release \
  --image ghcr.io/routstr/core@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa \
  --origin https://enclava.redsh1ft.com \
  --relay wss://relay.example --dry-run
```

It observes the origin with `enclava describe --json`, maps the six platform
facts, reads `provenance_builder_id` from the image's own Sigstore provenance
(`gh attestation verify` reports the build run as `invocationId`), signs the v2
content with `~/.enclava/routstr-release-nostr.key`, writes
`enclava-release-event.json`. With `--dry-run` it stops there: review the content, then use the printed `publish --release-pubkey … --relay …` command from the same directory to send those exact bytes. Do not rerun `release` to publish a reviewed artifact. Without `--dry-run`, it publishes immediately. It prints the origin, image,
measurement, runtime class, builder, signer, event ID and content.

Flags that matter:

| flag | use |
| --- | --- |
| `--dry-run` | sign and print, publish nothing; run this first |
| `--builder-id URL` | override the provenance lookup with the Actions run that built the image |
| `--describe-json FILE` | reuse JSON saved from a live observation of the same origin; historical bundle descriptions are rejected |
| `--key-file PATH` | sign with a different key (default `~/.enclava/routstr-release-nostr.key`) |
| `--release-pubkey HEX` | refuse unless the key file holds that pubkey |
| `--not-after UNIX` | expiry; set it for a record you intend to retire |

The command fails closed on the things that silently corrupt a record: a
deployment reporting a different `workload.image_digest` than `--image`, a
missing or malformed platform field, a failed or missing evidence authenticity or live-binding check, provenance not signed by the Enclava workflow on `main` (unless `--builder-id` explicitly overrides the lookup), or a key that is not the expected signer.

**Observation is local on purpose.** `enclava describe` needs a platform
session, and each run describes *one live deployment*. In CI it would mean
holding a platform credential in the repository, re-observing a possibly
different deployment on every re-run, and signing bytes nobody reviewed. CI
builds and signs the image; it does not publish release records.

**If you sign with a candidate key**, publish once with it, then re-sign the
same `content` (byte for byte — do not re-serialize) with the key clients pin.
Nostr tooling's "publish as mine" does exactly that. `scripts/enclava_release.py
publish` re-publishes the exact signed artifact in the current directory,
preserving its event ID; re-signing later produces a different event.

Retry a failed relay write with `publish` and the saved artifact; the node
runtime, the release ID and the team's key never belong in node configuration.
Operators deploy the signed image by digest and configure only their own
[node listing](discovery.md).

Keep the workflow at this repository, path and ref: `enclava create
--signer-subject` and the trust policy pin the build workflow's Fulcio identity
(`certificate_identity`, `workflow_ref`, `source_repository`). If migrating
from the `Routstr/routstr-core-enclava` builder, the parent repository is a
different signer even when the GHCR package is the same: verify its cosign
signature and provenance, then explicitly approve its workflow identity in the
deployment signer rule and client policy before deploying. The Nostr release
key does not replace either check. The image package is `ghcr.io/routstr/core`,
published with the repository's `GITHUB_TOKEN` (no personal PAT); the build
pushes only `:enclava` and `:enclava-<git-sha>`, and the ordinary build owns
`:latest`. Deploy by digest, not by any of these tags.
