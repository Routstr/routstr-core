# Run a node in a confidential enclave (Enclava)

This page is for operators who want their Routstr node running inside an **AMD
SEV-SNP enclave** on [Enclava](https://enclava.dev), so clients can verify
*which image* is running and *that the TLS connection they are using terminates
inside the guest*.

The node is an ordinary Routstr node. Everything in the
[Quick Start](quickstart.md) still applies — upstream, models, admin password,
wallet, payouts. This page covers only what is different: a signed image, a
read-only root filesystem, a platform CLI instead of Docker Compose, and two
extra tags in the node's own Nostr listing.

!!! note "You are trusting the platform's verifier, not just Routstr"
    Enclava supplies the hardware, the attestation proxy and the verifier this
    page calls. Routstr supplies the image and the release record. Read
    [What this does and does not prove](#11-what-this-does-and-does-not-prove)
    before you sell inference on it.

---

## What you end up with

| | |
|---|---|
| Image | `ghcr.io/routstr/core@sha256:…`, built and keyless-signed by this repository's `enclava-deploy.yml` |
| Runtime | AMD SEV-SNP guest; the platform reports a launch measurement and a signed descriptor naming the image digest |
| Origin | `https://<app>.<id>.enclava.run`, or your own domain |
| Node | normal Routstr node: same dashboard, same wallet, same upstreams |
| Extra | two tags in your kind-38421 listing, signed by **your** node key |

---

## Prerequisites

- An **Enclava account** and an organization. Signup supports email/password or
  a Nostr identity (`npub`).
- **Organization signing authority.** A fresh organization has none, and
  `enclava create` refuses without it. `enclava key setup` creates it.
- The **Enclava CLI** (see below). No Docker and no VPS: you deploy a published
  image by digest.
- Optional: a domain you control, if you do not want the platform subdomain.
- Optional: `cosign`, or the GitHub CLI, if you want to verify the image
  signature from your own machine. The GitHub CLI needs a GitHub account
  (`gh auth login`); `cosign` and the plain `curl` read below do not.

You do **not** need a GitHub account to deploy or to verify the image with
`cosign` or `curl`. The image, its signature and its provenance are all public
reads.

---

## 1. Install the Enclava CLI

Releases are at
[`enclava-labs/cap`](https://github.com/enclava-labs/cap/releases); pick the
archive for your platform (`enclava-linux-x86_64.tar.gz`,
`enclava-macos-aarch64.tar.gz`, …) and check it against `SHA256SUMS.txt`:

```sh
set -eu
VERSION=0.1.22
BASE="https://github.com/enclava-labs/cap/releases/download/v${VERSION}"
PLATFORM=linux-x86_64          # or macos-aarch64, linux-aarch64, ...

mkdir -p ~/.enclava/bin
rm -rf /tmp/enclava-dl && mkdir /tmp/enclava-dl
curl -fsSL -o "/tmp/enclava-dl/enclava-${PLATFORM}.tar.gz" "$BASE/enclava-${PLATFORM}.tar.gz"
curl -fsSL -o /tmp/enclava-dl/SHA256SUMS.txt "$BASE/SHA256SUMS.txt"

# SHA256SUMS.txt names the archive, so verify it under that name
grep " enclava-${PLATFORM}.tar.gz$" /tmp/enclava-dl/SHA256SUMS.txt \
  | (cd /tmp/enclava-dl && sha256sum -c -)
tar -xzf "/tmp/enclava-dl/enclava-${PLATFORM}.tar.gz" -C ~/.enclava/bin
export PATH="$HOME/.enclava/bin:$PATH"
```

!!! warning "`--version` lies; check for `[egress]` instead"
    Recent builds still print `enclava 0.1.1`. What matters is **[cap
    v0.1.20](https://github.com/enclava-labs/cap/releases/tag/v0.1.20)** or
    newer, which is the first that can express `[egress] mode =
    "public_internet"`. Verify the binary carries that support:

    ```sh
    strings ~/.enclava/bin/enclava | grep "\[egress\] allowlist host"
    ```

    An older binary defaults every tenant to `restricted` egress, and the node
    then reaches no relays, no mints and no upstreams.

---

## 2. Create the account and the organization

```sh
enclava signup --email          # or: enclava signup --nostr
enclava login --approve-logs    # --approve-logs is what lets you read workload logs later
enclava whoami                  # confirm the active organization
```

Then create the organization's signing authority. `key setup` **requires
`--backup-out`**: it writes the encrypted recovery backup before it changes any
remote state, so the backup is not a separate step.

```sh
enclava key setup --backup-out ~/.enclava/routstr-core-org-backup.json
```

That backup is the one irreversible step. It is what survives a lost laptop: the
organization keyring and the deployment keys derive from it. Keep the passphrase
and the backup file in different places, and do not store either on a machine
that also holds the deployment's storage password.

Re-export later (for example to a second medium) with the required `--out`:

```sh
enclava key backup --out ~/.enclava/routstr-core-org-backup-2.json
```

!!! note "Session scope"
    `enclava logs` needs the `apps:logs` scope. `enclava login --approve-logs`
    requests it; a session created without it cannot read logs — including the
    first-boot admin password.

---

## 3. Choose the image

Every push to `main` runs **Build signed image for Enclava**
(`.github/workflows/enclava-deploy.yml`), which builds `Dockerfile.enclava`,
pushes `:enclava` and `:enclava-<sha>`, keyless-signs the digest with cosign, and
attests SLSA provenance and an SBOM. The workflow run's summary prints the exact
line to deploy.

Take the **digest**, not a tag:

```sh
# copy the line from the run summary; the digest is the part after "@"
IMAGE="ghcr.io/routstr/core@sha256:4f8e3a2e65f4df4d80bde1c624ce4a3421914eea3ce376b0900f269a46d86d78"
```

`:enclava` is a mutable tag: whoever can push to the package can move it. A
digest cannot move. Deploy by digest.

### Verify the image before you trust it

The deployment itself will refuse an image whose signature does not match the
signer identity you pin, but check it yourself — this is the fact the whole
chain hangs on.

With `cosign`:

```sh
cosign verify \
  --certificate-identity 'https://github.com/Routstr/routstr-core/.github/workflows/enclava-deploy.yml@refs/heads/main' \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  "$IMAGE"
```

With the GitHub CLI — this one needs a GitHub account (`gh auth login`), and no
Python toolchain:

```sh
gh attestation verify "oci://$IMAGE" -R Routstr/routstr-core
```

With neither — anonymous registry reads, no account and no token. This path
reads the attestation, so compare what you see against the expected values
rather than treating it as a local signature check:

```sh
DIGEST="${IMAGE#*@}"
TOKEN=$(curl -s "https://ghcr.io/token?scope=repository:routstr/core:pull&service=ghcr.io" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')

# An OCI index: the image manifests, plus an attestation manifest.
curl -s -H "Authorization: Bearer $TOKEN" \
  -H 'Accept: application/vnd.oci.image.index.v1+json' \
  "https://ghcr.io/v2/routstr/core/manifests/$DIGEST" | python3 -m json.tool
```

That index lists the platform images plus one manifest annotated
`vnd.docker.reference.type: attestation-manifest`. Fetching both steps together
and printing the build identity:

```sh
DIGEST="${IMAGE#*@}"
TOKEN=$(curl -s "https://ghcr.io/token?scope=repository:routstr/core:pull&service=ghcr.io" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["token"])')
AUTH="Authorization: Bearer $TOKEN"
ACCEPT='Accept: application/vnd.oci.image.index.v1+json,application/vnd.oci.image.manifest.v1+json'

att=$(curl -s -H "$AUTH" -H "$ACCEPT" \
  "https://ghcr.io/v2/routstr/core/manifests/$DIGEST" \
  | python3 -c 'import json,sys
d=json.load(sys.stdin)
print(next(m["digest"] for m in d["manifests"]
           if (m.get("annotations") or {}).get("vnd.docker.reference.type") == "attestation-manifest"))')

blob=$(curl -s -H "$AUTH" -H "$ACCEPT" \
  "https://ghcr.io/v2/routstr/core/manifests/$att" \
  | python3 -c 'import json,sys
print(json.load(sys.stdin)["layers"][0]["digest"])')

curl -sL -H "$AUTH" "https://ghcr.io/v2/routstr/core/blobs/$blob" \
  | python3 -c 'import json,sys
d=json.load(sys.stdin)
internal=d["predicate"]["buildDefinition"]["internalParameters"]
print(d["predicateType"])
print(d["predicate"]["runDetails"]["builder"]["id"])
print(internal["github_workflow_ref"])'
```

The first line is `https://slsa.dev/provenance/v1`. **The third line is the one
to check against a constant:** it must be
`Routstr/routstr-core/.github/workflows/enclava-deploy.yml@refs/heads/main`, the
same string you pass to `--signer-subject`. The second is the build run
(`…/actions/runs/<id>/attempts/<n>`): `runDetails.builder.id` never names the
workflow, but it is not decoration either — `enclava verify` matches
`provenance_builder_id` **exactly**, so it cannot be carried across builds. Read
it from the same provenance as the digest and pin it in the policy (step 10).

`cosign` and `gh` appraise the signature locally against the identity you give
them; the `curl` path only reads the public attestation. All three agree on the
same facts, and only `gh` needs an account.

---

## 4. Get the deployment definition

```sh
git clone https://github.com/Routstr/routstr-core
cd routstr-core
# git checkout <latest release tag>
cat enclava.toml
```

`enclava.toml` describes the deployment and must match the image you are
deploying. Four entries are load-bearing:

| Setting | Why |
|---|---|
| `[storage] paths = ["/data", "/app/logs", "/app/.wallet"]` | Enclava runs the container on a **read-only root filesystem** and bind-mounts only declared `VOLUME`s. Each path here is a `VOLUME` in `Dockerfile.enclava`. Miss one and the node dies with `os error 30` (read-only filesystem), usually on first write to SQLite or the wallet. |
| `[unlock] mode = "password"` | storage is encrypted and `enclava unlock` (or the password file) is required on every restart |
| `[resources] cpu = "1"` | only `"1"` has been observed to negotiate; `"2"` returns `unsupported_cpu_shape` |
| `[egress] mode = "public_internet"` | the node talks to mints, relays, upstreams and BTC price feeds that cannot be enumerated in advance. `restricted` (the default) blocks all of it. |

!!! danger "[egress] is create-time only, and getting it wrong costs the volume"
    The network posture is fixed when the app is created (`create` sends it and
    later `deploy` calls do not re-send it). Changing it later means
    **destroy + recreate** — and `destroy` deletes the app's Kubernetes
    namespace, which deletes its storage volumes. `/data` does **not** survive a
    destroy, so neither does the node's npub or its wallet. Get `[egress]
    mode = "public_internet"` right on the first `create`, or accept a new
    identity.

---

## 5. Create the app

```sh
IMAGE="ghcr.io/routstr/core@sha256:<the digest from step 3>"

enclava create --image "$IMAGE" \
  --signer-subject 'https://github.com/Routstr/routstr-core/.github/workflows/enclava-deploy.yml@refs/heads/main'
```

`--signer-subject` is the Fulcio identity that is allowed to have signed the
image, and the platform refuses an image signed by anyone else. Pinning it to a
personal fork or a different workflow is a different trust decision, not a
convenience flag.

Keep the storage password in a file, `chmod 600`, before the first deploy:

```sh
install -m 600 /dev/null ~/.enclava/routstr-storage-password
# write the password into it with your editor, never with `echo` into shell history
```

Every restart needs it. Losing it is recoverable — `enclava recover` resets the
unlock password from the app's BIP39 recovery mnemonic — but only while you
still hold that mnemonic, and only if the volume itself survived: a `destroy`
or a recreate deletes the volume, and then there is nothing left to unlock.

The mnemonic is the part to watch. The CLI mints it at the first ownership claim
— the first `deploy`, not `create` — and stores it in the protected local
keystore. **It is never printed.** The `key setup` backup from step 2 was
written before any claim, so it carries deploy keys only. Backing up again after
the first deploy (step 6) is what makes the password recoverable.

`create` only creates the app; it does not deploy it. The command prints the
next step (`Next: run enclava deploy …`). Do not deploy yet: the node has to be
created with logging configured so you can read the password it prints on first
boot. Steps 6–8 handle that ordering.

---

## 6. Generate a log key, then deploy for the first time

The bootstrap admin password is printed **once**, to the node's own stdout, and
only a scrypt hash is stored. To read it you need a tenant-held log key **before
the first deploy**: without one, `enclava logs` returns
`encrypted_logs_required` (501) and the CLI exits without printing anything, so
you are locked out of `/admin` with no recovery path inside the enclave.

```sh
enclava log-key generate --app routstr-core \
  --key-id routstr-core-logs \
  --private-key-file ~/.enclava/routstr-core-logs.key
```

`--key-id` is required. The private key stays on your machine (the platform
stores only its public half); back it up with the rest of your secrets, because
the plaintext log exists nowhere else. A key generated **after** a deployment
does not retroactively cover it — it applies from the next deploy.

Now deploy. `log-key generate` already registered the key for the app (it
activates on the next deploy unless you passed `--no-activate`), so the deploy
command itself takes no log key:

```sh
enclava deploy --no-input \
  --image "$IMAGE" \
  --storage-password-file ~/.enclava/routstr-storage-password
```

A first password-mode deploy auto-claims the storage volume, so the storage
password file must already exist (step 5). Then read the password:

```sh
enclava logs --app routstr-core --log-private-key-file ~/.enclava/routstr-core-logs.key \
  | grep -i admin
```

`ENCLAVA_LOG_PRIVATE_KEY_BASE64URL` works instead of the file flag. A session
created without `--approve-logs` cannot read logs at all; re-run
`enclava login --approve-logs`.

### Back up again, now that the mnemonic exists

The first deploy claimed the storage volume, so the app's recovery mnemonic now
lives in the CLI keystore — and the step 2 backup predates it. Confirm, then
re-export:

```sh
enclava key status
# Stored recovery mnemonics: 1 app(s) — routstr-core
enclava key backup --out ~/.enclava/routstr-core-org-backup-after-claim.json
```

Keep that file off this machine. Repeat it after **every** claim — the first
deploy of an app, a `destroy` + recreate — because each claim mints a new
mnemonic, and an older backup only carries the ones that existed when it was
written. The CLI says so itself: *“`key backup` covers deploy keys plus any
mnemonics stored at deploy/claim time (default) … create a new one after each
claim.”* `enclava recover` re-stores the verified mnemonic in the keystore too,
and prints the same reminder.

Sign in at `https://<your-origin>/admin`, then
**Settings → Admin Settings → Change Admin Password**. Do not run a public node
on the bootstrap password, and do not paste these logs into a chat or through an
agent.

---

## 7. Optional: your own domain

```sh
enclava domains add --app routstr-core enclava.example.com
# publish the TXT record it prints, then:
enclava domains verify --app routstr-core enclava.example.com
```

!!! danger "Never put a TLS-terminating proxy or CDN in front of it"
    Attestation binds the TLS leaf key (`leaf_spki_sha256`) and the domain into
    the SNP `report_data`. A proxy or CDN that terminates TLS in front of the
    enclave breaks `transport.tls_channel_spki`, and no TEE-verifying client will
    accept the node. DNS-only proxying (grey cloud) is fine; terminating TLS is
    not.

Custom domains are issued a certificate by the platform. Keep the `_acme-challenge`
CNAME `enclava domains add` gives you pointed where it says, and leave the routing
record unproxied so renewals keep working.

---

## 8. Claim the TEE identity (optional)

**The node publishes this itself.** `routstr-core` reads one JSON file inside
the enclave and signs the claim into its own kind-38421. You are not editing
events by hand, and you do not repeat this on later image deploys.

For each origin **named in that file**, the listing carries two tags:

```text
["attestation", "enclava-tee", origin]
["enclava-node-v1", origin, organization_id, application_id, org_keyring_sha256]
```

Every origin in the file is also advertised as a `u` endpoint, whatever
`http_url` says. Only the origins in the file get the tags — so if the node also
advertises a platform subdomain, an onion URL or a second domain that a client
might pin, list it too. A TEE client that pins an untagged origin fails closed
with `ENCLAVA_IDENTITY_MISMATCH`. The simplest safe shape is one origin in the
file, matching `http_url`.

The first tag advertises the capability. The second is **your** attribution
claim: your org, your app, your org keyring fingerprint. It is signed by your
node key, not by Routstr, and it is not an endorsement by anyone. A client that
pins your coordinate and origin checks that a fresh proof matches this claim.

Get the three values from your own deployment — this needs the node from step 6
to be running and serving the origin you will claim:

```sh
ORIGIN=https://your-origin
enclava describe "$ORIGIN" --json | jq '{
  organization_id: .platform.organization_id,
  application_id: .platform.application_id,
  org_keyring_sha256: .observed_anchors.org_keyring_sha256
}'
```

Confirm them against your Enclava account and org keyring — `describe` reports
observations, not approval. Because §6 already deployed, deliver the listing on a
later `deploy` (a new digest or the same one) rather than on `create`:

```sh
set -eu
: "${IMAGE:?}" "${ORIGIN:?}" "${ORG_ID:?}" "${APP_ID:?}" "${KEYRING_SHA256:?}"

listing=$(mktemp)
trap 'rm -f "$listing"' EXIT
jq -cn --arg origin "$ORIGIN" \
  --arg org "$ORG_ID" --arg app "$APP_ID" --arg keyring "$KEYRING_SHA256" \
  '{origins:{($origin):{organization_id:$org,
     application_id:$app, org_keyring_sha256:$keyring}}}' > "$listing"

enclava deploy --no-input --image "$IMAGE" \
  --storage-password-file ~/.enclava/routstr-storage-password \
  --set-file "ROUTSTR_ENCLAVA_LISTING=$listing"
```

How it reaches the node: `--set-file` writes the content into the workload's
config store, which the platform delivers as a file under
`/state/.enclava/config/`, not as a process environment variable.

On the node side, the behavior below is what this repository implements and
tests: the worker polls `/state/.enclava/config/ROUTSTR_ENCLAVA_LISTING`,
validates it, and republishes when the content changes — **no node restart and
no hand-edited event**. On the platform side, the store is documented as
applying a key at the workload's next boot (the CLI prints that note itself:
*“config values apply to the workload at its next boot … a running app may keep
using previously-consumed values until then”*). Treat a value delivered after
boot as taking effect on the next boot unless you have confirmed otherwise for
your platform release, and the safe default is to deliver the listing with the
deploy that starts the node.

The store persists across deployments, so you can also add or correct the
listing later without rebuilding the image — allow for one boot cycle:

```sh
enclava config set --app routstr-core "ROUTSTR_ENCLAVA_LISTING=$(cat "$listing")"
```

The platform keeps only the key name, not the value. The inline form above puts
content in the process argument list, so prefer `--set-file` on a deploy or a
hosted value file if your shell history is recorded.

Validation is strict and fails closed: `origins` is the only top-level key,
each entry has exactly the three fields above, UUIDs are lowercase hyphenated,
the fingerprint is 64 lowercase hex digits, duplicate JSON keys invalidate the
whole mapping, and an origin must be a canonical public HTTPS origin (no
credentials, path, trailing slash or default port). A malformed file never
yields a partial claim: the node treats the whole mapping as empty and
republishes **without either tag**. That is a withdrawal, not a no-op — a typo
silently drops TEE from a live listing on the next announce tick, so re-check
the tags after any edit. (If the node is left with no endpoint at all it idles
instead, and the previously published event stays on the relays it reached.)

Config is reusable: an unchanged identity can be reused when the image changes.
To stop claiming TEE for a node you still advertise, deploy `origins:{}` and
keep a normal HTTP/onion endpoint; the node then publishes without the tags.

Verify what your node signed. The node reports its own identity:

```sh
curl -s https://<your-origin>/v1/info | jq '{npub, http_url}'
```

Then read its latest kind-38421 from the relays it publishes to and confirm the
two tags are present, each exactly once, for your origin and with your three
values:

```sh
RELAY=wss://relay.routstr.com
NPUB=$(curl -s https://<your-origin>/v1/info | jq -r .npub)
nak req -k 38421 -a "$NPUB" "$RELAY" \
  | jq -c '{created_at, tags: [.tags[] | select(.[0] == "attestation" or .[0] == "enclava-node-v1")]}'
```

(`nak` is one reader; any Nostr client that returns raw events works.) Each tag
must appear exactly once. Exactly once matters: the SDK rejects a listing with a
duplicated tuple, zero tuples, or a tuple with extra elements — it does not take
the first one it finds.

A client can do this for you, but not with `routstrd providers tee` alone. That
command reports the **daemon's** mode plus a local check of the pins in its own
`config.json`; `checkEnclavaPinListing` performs no I/O and no appraisal, and the
daemon documents that passing it is not a successful live appraisal. It only
validates an origin you already pinned and that discovery already stored — it
will not validate an arbitrary origin you name, and it has no CLI subcommand for
that. Until it does, use the `nak` read above.

---

## 9. Configure the node like any other node

Nothing here changes because it is an enclave. Follow
[Quick Start](quickstart.md) phases 2–4:

- **Back up first.** The node writes to three volumes, and a copy of one is
  not a copy of the node. `/data` holds the SQLite database, the vault key
  (`/data/routstr_secret.key`) that decrypts the nsec, and the terminal-loss
  journal. `/app/.wallet` holds the Cashu wallet — proofs, keysets and the
  operation lock — opened as `db=".wallet"` relative to `/app` and declared a
  volume of its own in `Dockerfile.enclava`: **this is where the sats live, and
  `/data` does not contain them**. `/app/logs` holds `app.log` and
  `usage_analytics.db`; regenerable, but the volume must exist or the first
  write fails with `os error 30`. The CLI has no export or snapshot command:
  treat a volume as backed up only if you can reproduce it outside the enclave
  (keep your own copy of the storage password and of anything the node cannot
  regenerate). Losing `/data` loses the npub; losing `/app/.wallet` loses the
  balance; `AUTO_GENERATE_NSEC=true` will mint a new identity silently rather
  than warn you.
- Add an **upstream** (OpenAI, Anthropic, OpenRouter, …) and enable models.
- Set **`http_url`** to your canonical origin. With no listing origins
  configured, the listing worker publishes nothing until it is set. With a
  listing file, every origin in that file is advertised regardless — so keep
  `http_url` equal to the origin you claim, or you advertise an unattested
  endpoint alongside an attested one.
- Send **one small paid request** and confirm it debits and settles.

The admin API redacts the nsec and can only *set* it, but it is not
unrecoverable: it is stored as `encrypted_nsec` in the database, encrypted with
the vault key at `/data/routstr_secret.key`. `scripts/reveal_nsec.py` decrypts it
when given that key. So the nsec survives exactly as long as `/data` does —
identity continuity is volume continuity, and the vault key is the thing to
protect.

---

## 10. Verify the deployment

`describe` observes; `verify` appraises.

```sh
enclava describe "https://your-origin" --json \
  | jq '{image: .workload.image_digest, measurement: .amd.measurement,
         runtime: .platform.runtime_class,
         platform: .platform.platform_release_version}'
```

`workload.image_digest` must equal the digest you deployed. Then appraise
against a policy you wrote:

```sh
enclava describe "https://your-origin" --policy-skeleton my-policy.json
# edit: pin the digest, the origins, the sigstore identity and the TCB floor
enclava verify --policy my-policy.json --save-bundle bundle.bin --json "https://your-origin"
```

`--policy-skeleton` is trust-on-first-use: it copies whatever the target claims.
The one block it **cannot** fill is `sigstore` — every field ships as
`REPLACE_WITH_*`, and a skeleton left as written fails `supply_chain.signatures`.
These are the nine values, for an image built by this repository:

| `sigstore` field | Value |
|---|---|
| `certificate_identity` | `https://github.com/Routstr/routstr-core/.github/workflows/enclava-deploy.yml@refs/heads/main` — the same string you passed to `--signer-subject` (step 5) |
| `oidc_issuer` | `https://token.actions.githubusercontent.com` |
| `source_repository` | `Routstr/routstr-core` — `owner/repo`; a full URL fails |
| `workflow_ref` | `Routstr/routstr-core/.github/workflows/enclava-deploy.yml@refs/heads/main` — line 3 of the provenance read in step 3 |
| `provenance_builder_id` | line 2 of that read, `https://github.com/Routstr/routstr-core/actions/runs/<id>/attempts/<n>` — **per build**, matched exactly |
| `fulcio_roots_der_base64` | the Fulcio root, from Sigstore's `trusted_root.json` |
| `fulcio_intermediates_der_base64` | the matching Fulcio intermediate |
| `trusted_fulcio_root_sha256` | SHA-256 of the root certificate's DER |
| `rekor_spki_der_base64` | the Rekor transparency-log public key |

Sigstore publishes the last four in its trust root. This fills them and checks
the root hash:

```sh
curl -fsSL https://raw.githubusercontent.com/sigstore/root-signing/main/targets/trusted_root.json \
  -o trusted_root.json

jq --slurpfile tr trusted_root.json '
  .sigstore.fulcio_roots_der_base64 =
    [$tr[0].certificateAuthorities[] | select(.validFor.end == null)
     | .certChain.certificates[-1].rawBytes]
  | .sigstore.fulcio_intermediates_der_base64 =
    [$tr[0].certificateAuthorities[] | select(.validFor.end == null)
     | .certChain.certificates[0:-1][].rawBytes]
  | .sigstore.rekor_spki_der_base64 =
    [$tr[0].tlogs[] | select(.baseUrl == "https://rekor.sigstore.dev")
     | .publicKey.rawBytes]
' my-policy.json > my-policy.filled.json

# SHA-256 of the root DER; put it in trusted_fulcio_root_sha256 as a one-element array
jq -r '.certificateAuthorities[] | select(.validFor.end == null)
       | .certChain.certificates[-1].rawBytes' trusted_root.json \
  | base64 -d | sha256sum        # macOS: base64 -D | shasum -a 256
```

Then pin the image itself: `target.image_digests`,
`amd.allowed_measurements`, and the `target.origins` / `deployment_ids` you
actually claim. Leave `required_checks` alone — removing a check does not make
the appraisal stricter, it makes it pass more easily.

Because `provenance_builder_id` is a run URL, **the policy is per build**: a new
image digest needs a new policy, not just a new `target.image_digests` entry.

Keep the saved bundle and the appraisal JSON: they are the evidence a later
dispute is settled against.

A `PASS` requires every policy-required check to pass; a missing or ambiguous
required fact is `INCONCLUSIVE`, never a pass.

---

## 11. What this does and does not prove

**Proves.** That the TLS connection terminates in a SEV-SNP guest whose launch
measurement matches the one you pinned, and whose signed deployment descriptor
names a particular image digest; that this image digest is the one this
repository built in a pinned GitHub Actions workflow (cosign + SLSA, matching the
`--signer-subject` identity); that the guest's policy is not in debug mode and
meets the TCB floor you pinned; and that the origin's own node key signed the
org/app/keyring claim you see.

The measurement and the digest are **independent** committed values, pinned
separately: `amd.allowed_measurements` holds the 48-byte SNP launch measurement,
while the image is bound by `target.image_digests` plus `supply_chain.image_policy`
against the signed descriptor. Do not read either as proving the other.

**Does not prove.** That the node is honest about model pricing, that its
upstream serves what it claims, that the operator will pay out, or that the
operator is the organization you think — the org/app tuple is
*self-asserted attribution*, not endorsement.

**A release record may be missing.** A client that requires TEE resolves a
signed kind-8428 release from the signer it pins, matching **both** the image
digest and the SNP measurement. Until such a record exists, a verifying client
fails closed with `ENCLAVA_RELEASE_NOT_FOUND` — expected, not a
misconfiguration.

Which of the two values moves is worth knowing before you file a bug:

- the **image digest** changes on every image build, so every new image needs a
  record that names it;
- the **measurement** is the SEV-SNP launch measurement. Measured on this
  platform: two different Routstr image digests released nine days apart, both
  on platform release `production-kata431-2026.10.30.1`, attested the **same**
  measurement `6320ad30…`. So here the measurement tracks the platform's launch
  shape, not the application image.

That is an observation, not a guarantee: the measurement is whatever the
platform boots, so treat a change to it — a platform release, a different
runtime class, altered launch shape — as needing a new record. The digest and
the measurement are pinned separately in the verified policy, so neither can
stand in for the other.

Only the signer of the release record can authorize a new
`(digest, measurement)` pair. See [the release record](enclava-release.md).

---

## Operations

### Restarts

Storage is password-encrypted, so every restart needs the password:

```sh
enclava unlock --app routstr-core --password-file ~/.enclava/routstr-storage-password
enclava status
```

Auto-unlock is not available; `enclava auto-unlock enable` refuses by design.

### Logs

```sh
enclava logs --app routstr-core \
  --log-private-key-file ~/.enclava/routstr-core-logs.key
```

`enclava logs` has no key of its own: it needs either that flag or
`ENCLAVA_LOG_PRIVATE_KEY_BASE64URL`. Hosted log encryption uses a per-app key.
`enclava log-key generate --key-id <ID>` creates a tenant-held private key and
registers only its public half; `log-key list` shows what is registered,
`select --key-id <ID>` picks the key for future deploys, and `revoke --key-id
<ID>` retires one. The plaintext log does not exist anywhere else, so back up the
private key with the rest of your secrets. A key rotated after a deployment only
takes effect for the log lines written from the next deploy onward.

### Upgrading the image

```sh
enclava deploy --no-input --image ghcr.io/routstr/core@sha256:<new digest> \
  --storage-password-file ~/.enclava/routstr-storage-password
```

`/data` and `/app/.wallet` are preserved, so the node keeps its npub and its
balance. Your listing config does not need to change. Redeploying by digest —
rather than by tag — is what keeps the evidence honest.

Two things do change, and both are easy to miss:

- `provenance_builder_id` in your trust policy is the **run URL** of the build
  that produced the image, so it moves with every digest. Re-read it from the
  new provenance (step 3) and update the policy, or `verify` fails
  `supply_chain.signatures`.
- a TEE-required client also wants a new team-signed kind-8428 record naming the
  new digest; without it the client fails closed with
  `ENCLAVA_RELEASE_NOT_FOUND` (see §11).

### Diagnostics worth knowing

| Symptom | Cause |
|---|---|
| `os error 30` on boot | a write path is missing from `[storage] paths` and not declared `VOLUME` in the image |
| `unsupported_cpu_shape` on create | `[resources] cpu` other than `"1"` |
| node locked after a restart | storage is password-encrypted: run `enclava unlock` |
| storage password forgotten | recoverable from the app's BIP39 mnemonic: `enclava key restore <post-claim backup>`, then `enclava recover --app routstr-core` while the app is locked |
| `Published listing announcement to 0/3 relays` | egress is `restricted` (create-time), or relays are unreachable |
| `[Errno 101] Network is unreachable` from upstream calls | same: egress posture |
| `cosign_verification_failed` on deploy | the image is unsigned, or the pinned `--signer-subject` is not its Fulcio identity |
| `portable_verification_material_unavailable` on deploy | the signature verified but its portable attestation material is missing — typically a build that did not push the index-bound provenance |
| `enclava logs` prints `encrypted_logs_required` and exits | no encrypted log key was registered for the app; the first-boot admin password is unrecoverable, start over with a log key (§6) |
| `enclava logs` fails with `missing_scope` | the session lacks `apps:logs`; run `enclava login --approve-logs` |
| client refuses with `ENCLAVA_RELEASE_NOT_FOUND` | no kind-8428 record from the pinned signer matches your `(digest, measurement)` |
| client refuses with `ENCLAVA_ATTESTATION_REJECTED` | appraisal failed — a proxy/CDN terminating TLS in front of the enclave, a changed platform release, or a policy older than the deployment |
| client refuses with `ENCLAVA_POLICY_MISMATCH` | the attested digest or measurement is not what the client's record pins |
| client refuses with `tee_requires_restart` (409) | the client's on-disk pins changed after it loaded its trust; restart the client |
| node publishes nothing | no `http_url` **and** no listing origins, or no reachable endpoint |
| listing lost its two tags after an edit | the listing file was rejected as a whole; the node republished without either tag |
| new npub after a restart | `/data` was lost or the storage password changed |

---

## See also

- [Discovery](discovery.md) — listing format, the two Enclava tags, and the config the node reads
- [The release record](enclava-release.md) — what a kind-8428 asserts and how it is published
- [Deployment](deployment.md) — the ordinary Docker Compose stacks
- [Quick Start](quickstart.md) — upstream, models, admin password, wallet
- Enclava platform: <https://enclava.dev> and
  <https://github.com/enclava-labs/cap> (releases, `SHA256SUMS.txt`, issue tracker)
