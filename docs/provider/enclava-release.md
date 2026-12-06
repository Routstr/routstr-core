# Enclava image release record (kind 8428)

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
not belong in this record. The release job builds `platform` from the
deployment's own observation; a record that omits a field, adds an unknown one,
or carries a malformed value is refused before signing. The retired `v1` record
is the same object without `platform` or `not_after`.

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

## Team release publication

1. Configure the GitHub Actions **`enclava-release` environment** with a rule
   limiting deployments to `main` and required reviewer(s). Set its secret
   `ENCLAVA_RELEASE_NSEC` to the dedicated Routstr release signing key (never a
   personal key and never the node NSEC). Set environment variables
   `ENCLAVA_RELEASE_PUBKEY` to the expected lowercase 64-hex public key and
   `ENCLAVA_RELEASE_RELAY` to a public `wss://` relay URL without credentials.
   Distribute the release pubkey independently, out of band.

   The release key is a trust anchor: whoever holds it can mint an image
   release record for any digest. Hold it in the Routstr org (shared secret
   store), rotate it deliberately, and pin the new pubkey in client releases
   before the first record signed by the new key is published.

   The image package is `ghcr.io/routstr/core`, published with the
   repository's `GITHUB_TOKEN` (no personal PAT). Ensure the workflow can
   write the package and Enclava can pull it. This workflow pushes only
   `:enclava` and `:enclava-<git-sha>`; the ordinary build owns `:latest`.
   Deploy by digest, not by any of these tags.
   For the v2 profile the release job needs one of:

   - `ENCLAVA_PLATFORM_JSON` — the seven reviewed fields as a JSON object
     (escape hatch; set it when the origin cannot be observed from a runner), or
   - `ENCLAVA_ORIGIN` plus `ENCLAVA_CLI_VERSION` and `ENCLAVA_CLI_SHA256` — the
     job downloads that pinned `enclava-linux-x86_64.tar.gz` release asset,
     checks its SHA-256, runs `enclava describe <origin> --json`, refuses the
     run unless the observed `workload.image_digest` equals the built digest,
     and composes the profile from
     `.amd.measurement`, `.platform.{runtime_class,platform_release_version,attestation_proxy_digest,caddy_digest}`
     and `.observed_anchors.policy_signing_pubkey`. The
     `provenance_builder_id` is this workflow run.

   `ENCLAVA_RELEASE_NOT_AFTER` optionally sets the v2 expiry in Unix seconds.
2. Dispatch **Build signed image for Enclava** on `main` and enable
   `publish_release`. Keep the workflow at this repository, path and ref:
   `enclava create --signer-subject` and the trust policy pin its Fulcio
   identity (`certificate_identity`, `workflow_ref`, `source_repository`).
   If migrating from the `Routstr/routstr-core-enclava` builder, the parent
   repository is a different signer even when the GHCR package is the same.
   Verify its cosign signature and provenance, then explicitly approve its
   workflow identity in the deployment signer rule and client policy before
   deploying. The Nostr release key does not replace either check.
   Normal pushes and dispatches without opt-in still build
   without Nostr publication. The release job requires the build, cosign
   signature, provenance and SBOM steps to have succeeded.
3. After relay acknowledgement the job reports the signed record's ID for the
   release team's audit. Download Actions artifact `enclava-release-event` to
   retain `enclava-release-event.json`. Neither this artifact, its event ID,
   nor the team's key belongs in node configuration. Operators deploy the
   signed image by digest and configure only their own [node listing](discovery.md).

A failed or missing relay acknowledgement fails the publish job (it does not
roll back the GHCR image). The artifact is saved **before** the relay write:
retry with the same signed JSON to preserve the ID. With `nostr-sdk==0.45.1`
installed and the public file in the current directory, run
`python /path/to/scripts/enclava_release.py publish` with only
`ENCLAVA_RELEASE_PUBKEY` and `ENCLAVA_RELEASE_RELAY` set. Re-signing at a
later time produces a different event, not a retry of the original.
