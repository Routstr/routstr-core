"""Sign or publish a public Enclava image release record (no application startup)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from nostr_sdk import (
    AckPolicy,
    Client,
    Event,
    EventBuilder,
    Keys,
    Kind,
    RelayUrl,
    SendEventTarget,
)

ARTIFACT = Path("enclava-release-event.json")

REPOSITORY = r"ghcr\.io/[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+"
DIGEST = r"sha256:[0-9a-f]{64}"

# Mirrors `parseEnclavaReleasePlatform` in @routstr/sdk: a narrow wire format,
# not a place to splice in a verifier policy. Unknown keys are refused below.
PLATFORM_FIELDS = {
    "measurement": r"[0-9a-f]{96}",
    "runtime_class": r"[a-z0-9][a-z0-9._-]{0,127}",
    "platform_release_version": r"[a-zA-Z0-9][a-zA-Z0-9._+-]{0,127}",
    "attestation_proxy_digest": DIGEST,
    "caddy_digest": DIGEST,
    "policy_signing_pubkey": r"[0-9a-f]{64}",
    "provenance_builder_id": (
        r"https://github\.com/Routstr/routstr-core/actions/runs/[1-9][0-9]*/attempts/[1-9][0-9]*"
    ),
}

V1_SCHEMA = "routstr.enclava-image-release.v1"
V2_SCHEMA = "routstr.enclava-image-release.v2"
SCHEME = "enclava-tee"

# The six platform facts a release record pins. They are observed from a live
# deployment, so the observation is a local operator step, never a CI one: the
# platform values belong to the enclave that runs the image, and a CI job that
# re-observes on every dispatch would describe a different deployment each time.
OBSERVED_FIELDS = {
    field: pattern
    for field, pattern in PLATFORM_FIELDS.items()
    if field != "provenance_builder_id"
}

# `enclava describe <origin> --json` path -> platform field. One mapping, here,
# so nobody transcribes hex values or 64-bit numbers by hand.
DESCRIBE_SOURCES = {
    "measurement": "amd.measurement",
    "runtime_class": "platform.runtime_class",
    "platform_release_version": "platform.platform_release_version",
    "attestation_proxy_digest": "platform.attestation_proxy_digest",
    "caddy_digest": "platform.caddy_digest",
    "policy_signing_pubkey": "observed_anchors.policy_signing_pubkey",
}
DESCRIBE_IMAGE_DIGEST = "workload.image_digest"

DEFAULT_KEY_FILE = "~/.enclava/routstr-release-nostr.key"
GH_REPOSITORY = "Routstr/routstr-core"

# Unix seconds through the last second of year 9999, matching the SDK. In
# particular, milliseconds from Date.now() are refused rather than read as
# tens of thousands of years.
MAX_NOT_AFTER = 253402300799


def _validate_shape(
    value: Any, fields: dict[str, str], *, label: str, prefix: str
) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    missing = sorted(set(fields) - set(value))
    if missing:
        raise ValueError(f"{label} is missing: {', '.join(missing)}")
    extra = sorted(set(value) - set(fields))
    if extra:
        raise ValueError(f"{label} has unknown fields: {', '.join(extra)}")
    for field, pattern in fields.items():
        item = value[field]
        if not isinstance(item, str) or not re.fullmatch(pattern, item):
            raise ValueError(f"invalid {prefix}.{field}")
    return {field: value[field] for field in fields}


def validate_platform(value: Any) -> dict[str, str]:
    """Validate the platform profile exactly as the SDK does; return a copy."""
    return _validate_shape(
        value, PLATFORM_FIELDS, label="platform profile", prefix="platform"
    )


def validate_not_after(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("not_after must be integer Unix seconds")
    if value < 0 or value > MAX_NOT_AFTER:
        raise ValueError("not_after must be Unix seconds (not milliseconds)")
    return value


def release_content(
    image: str,
    digest: str,
    *,
    platform: dict[str, str] | None = None,
    not_after: int | None = None,
    legacy_v1: bool = False,
) -> str:
    """Build the signed content string. v2 is the default; v1 is explicit only."""
    if legacy_v1:
        if platform is not None or not_after is not None:
            raise ValueError(
                "the legacy v1 record cannot carry a platform profile or not_after"
            )
        record: dict[str, Any] = {
            "schema": V1_SCHEMA,
            "scheme": SCHEME,
            "image": f"{image}@{digest}",
            "image_digest": digest,
        }
    else:
        if platform is None:
            raise ValueError(
                "the v2 record requires a platform profile (--platform-json)"
            )
        record = {
            "schema": V2_SCHEMA,
            "scheme": SCHEME,
            "image": f"{image}@{digest}",
            "image_digest": digest,
            "platform": validate_platform(platform),
        }
        if not_after is not None:
            record["not_after"] = validate_not_after(not_after)
    # Deterministic separators; Python preserves integer precision, so a
    # verified platform profile needs no number round-tripping.
    return json.dumps(record, separators=(",", ":"))


def sign_release(
    image: str,
    digest: str,
    pubkey: str,
    secret: str,
    *,
    platform: dict[str, str] | None = None,
    not_after: int | None = None,
    legacy_v1: bool = False,
) -> Event:
    if not re.fullmatch(REPOSITORY, image):
        raise ValueError("expected a lowercase, untagged GHCR image name")
    if not re.fullmatch(DIGEST, digest):
        raise ValueError("expected a sha256 image digest")
    if not re.fullmatch(r"[0-9a-f]{64}", pubkey):
        raise ValueError("configure a pinned 32-byte hex release pubkey")
    content = release_content(
        image, digest, platform=platform, not_after=not_after, legacy_v1=legacy_v1
    )
    try:
        keys = Keys.parse(secret)
    except Exception:
        raise ValueError("invalid release signing key") from None
    if keys.public_key().to_hex() != pubkey:
        raise ValueError("signing key does not match the pinned release pubkey")
    return EventBuilder(Kind(8428), content).finalize(keys)


async def publish(event: Event, pubkey: str, url: str) -> None:
    if (
        not event.verify()
        or event.kind().as_u16() != 8428
        or event.author().to_hex() != pubkey
    ):
        raise ValueError("not a valid release event from the configured signer")
    parsed = urlsplit(url)
    if (
        parsed.scheme != "wss"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("configure a credential-free wss relay URL")
    relay = RelayUrl.parse(url)
    client = Client()
    try:
        async with asyncio.timeout(45):
            await client.add_relay(relay)
            await client.connect()
            result = await client.send_event(
                event,
                target=SendEventTarget.to([relay]),
                ack_policy=AckPolicy.all(),
                ok_timeout=timedelta(seconds=20),
            )
            if result.failed or relay not in result.success:
                raise RuntimeError("release relay did not acknowledge the event")
    finally:
        await client.shutdown()


def _platform_from_file(path: Path) -> dict[str, str]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"platform profile not found: {path}") from None
    except json.JSONDecodeError as error:
        raise ValueError(f"platform profile is not valid JSON: {error}") from None
    return validate_platform(value)


def _get(data: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(data, dict) or part not in data:
            return None
        data = data[part]
    return data


def split_image_ref(value: str) -> tuple[str, str]:
    """Split `repo@sha256:…` and validate both halves."""
    image, _, digest = value.partition("@")
    if not re.fullmatch(REPOSITORY, image):
        raise ValueError("expected a lowercase, untagged GHCR image name")
    if not re.fullmatch(DIGEST, digest):
        raise ValueError("expected a sha256 image digest")
    return image, digest


def canonical_origin(origin: str) -> str:
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.netloc != parsed.hostname
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("expected a canonical HTTPS origin without path or port")
    return f"https://{parsed.hostname}"


def observe_origin(origin: str, binary: str | None = None) -> dict[str, Any]:
    """Collect a live observation using the platform CLI."""
    origin = canonical_origin(origin)
    exe = (
        binary
        or shutil.which("enclava")
        or str(Path("~/.enclava/bin/enclava").expanduser())
    )
    if not Path(exe).exists() and shutil.which(exe) is None:
        raise ValueError(
            f"enclava CLI not found ({exe}); install it or pass --describe-json"
        )
    result = subprocess.run(
        [exe, "describe", origin, "--json"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise ValueError(
            f"enclava describe {origin} failed: {result.stderr.strip()[:400]}"
        )
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise ValueError(f"enclava describe returned invalid JSON: {error}") from None


def platform_from_describe(
    describe: Any, image_digest: str, origin: str
) -> dict[str, str]:
    """Map a live observation to the six platform fields, refusing drift.

    The observation is evidence about one deployment; it must be the deployment
    running the digest being released, or the record would pin one image to
    another image's measurement.
    """
    if not isinstance(describe, dict):
        raise ValueError("describe output must be a JSON object")
    if describe.get("historical") is not False or describe.get(
        "target_origin"
    ) != canonical_origin(origin):
        raise ValueError("expected a live observation of the requested origin")
    for check in (
        "certificate_chain_internally_consistent",
        "report_signature_verifies",
        "vcek_report_binding_verifies",
        "report_data_self_consistent",
        "workload_artifacts_internally_consistent",
        "live_context_matches_bundle.target_origin",
        "live_context_matches_bundle.challenge_nonce",
        "live_context_matches_bundle.tls_channel_leaf",
    ):
        if _get(describe, f"evidence_authenticity.{check}") is not True:
            raise ValueError(f"missing or failed evidence check: {check}")
    observed = _get(describe, DESCRIBE_IMAGE_DIGEST)
    if not isinstance(observed, str) or not re.fullmatch(DIGEST, observed):
        raise ValueError(f"describe output has no {DESCRIBE_IMAGE_DIGEST}")
    if observed != image_digest:
        raise ValueError(
            f"the deployment runs {observed}, not the image being released "
            f"({image_digest})"
        )
    platform = {field: _get(describe, path) for field, path in DESCRIBE_SOURCES.items()}
    absent = sorted(field for field, item in platform.items() if item is None)
    if absent:
        raise ValueError(
            "describe output is missing the platform fields: " + ", ".join(absent)
        )
    return _validate_shape(
        platform,
        OBSERVED_FIELDS,
        label="observed platform profile",
        prefix="platform",
    )


def builder_id_from_attestation(image: str, digest: str) -> str:
    """Read the build run from the image's own Sigstore provenance.

    `provenance_builder_id` is a fact about the build, not about whoever signs
    the release record, and the verifier checks it against the image's
    provenance. `invocationId` is exactly the run URL it expects.
    """
    gh = shutil.which("gh")
    if gh is None:
        raise ValueError(
            "gh not found; pass --builder-id (the Actions run that built the image)"
        )
    result = subprocess.run(
        [
            gh,
            "attestation",
            "verify",
            f"oci://{image}@{digest}",
            "-R",
            GH_REPOSITORY,
            "--cert-identity",
            f"https://github.com/{GH_REPOSITORY}/.github/workflows/enclava-deploy.yml@refs/heads/main",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise ValueError(
            "could not read the image's provenance; pass --builder-id. "
            f"gh said: {result.stderr.strip()[:400]}"
        )
    try:
        builder = json.loads(result.stdout)[0]["verificationResult"]["statement"][
            "predicate"
        ]["runDetails"]["metadata"]["invocationId"]
    except (json.JSONDecodeError, KeyError, IndexError, TypeError):
        raise ValueError(
            "the image's provenance has no build invocation; pass --builder-id"
        ) from None
    if not isinstance(builder, str) or not re.fullmatch(
        PLATFORM_FIELDS["provenance_builder_id"], builder
    ):
        raise ValueError(f"unexpected provenance builder {builder!r}")
    return builder


def key_from_file(path: str | Path) -> Keys:
    try:
        secret = Path(path).expanduser().read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raise ValueError(f"release signing key not found: {path}") from None
    try:
        return Keys.parse(secret)
    except Exception:
        raise ValueError(f"not a Nostr secret key: {path}") from None


def prepare_release(
    image_ref: str,
    origin: str,
    *,
    describe: Any,
    builder_id: str | None = None,
    not_after: int | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Compose the v2 content from one live observation; refuse any drift."""
    image, digest = split_image_ref(image_ref)
    platform = platform_from_describe(describe, digest, origin)
    platform["provenance_builder_id"] = builder_id or builder_id_from_attestation(
        image, digest
    )
    content = release_content(image, digest, platform=platform, not_after=not_after)
    return content, digest, platform


def _describe_from(args: argparse.Namespace) -> Any:
    if args.describe_json:
        try:
            return json.loads(Path(args.describe_json).read_text(encoding="utf-8"))
        except FileNotFoundError:
            raise ValueError(
                f"describe output not found: {args.describe_json}"
            ) from None
        except json.JSONDecodeError as error:
            raise ValueError(f"describe output is not valid JSON: {error}") from None
    return observe_origin(args.origin, args.enclava_bin)


def release_command(args: argparse.Namespace) -> None:
    """Observe one deployment locally, sign, and publish one 8428."""
    if not args.image or not args.origin:
        raise SystemExit("release requires --image and --origin")
    if args.describe_json is None:
        print(f"Observing {args.origin} with the enclava CLI")
    content, digest, platform = prepare_release(
        args.image,
        args.origin,
        describe=_describe_from(args),
        builder_id=args.builder_id,
        not_after=args.not_after,
    )
    keys = key_from_file(args.key_file)
    signing_pubkey = keys.public_key().to_hex()
    expected = args.release_pubkey or os.environ.get("ENCLAVA_RELEASE_PUBKEY")
    if expected and expected != signing_pubkey:
        raise ValueError(
            f"the signing key is {signing_pubkey}, not the expected {expected}"
        )
    event = EventBuilder(Kind(8428), content).finalize(keys)
    ARTIFACT.write_text(event.as_json() + "\n", encoding="utf-8")

    print(f"Origin:      {args.origin}")
    print(f"Image:       {args.image}")
    print(f"Measurement: {platform['measurement']}")
    print(
        f"Platform:    {platform['runtime_class']} {platform['platform_release_version']}"
    )
    print(f"Builder:     {platform['provenance_builder_id']}")
    print(f"Signer:      {signing_pubkey}")
    print(f"Event:       {event.id().to_hex()}")
    print(f"Content:     {content}")
    print(f"Artifact:    {ARTIFACT}")

    relay = args.relay or os.environ.get("ENCLAVA_RELEASE_RELAY")
    if args.dry_run:
        print("Dry run: not published. After review, publish this exact artifact:")
        print(
            shlex.join(
                [
                    "python",
                    str(Path(__file__).resolve()),
                    "publish",
                    "--release-pubkey",
                    signing_pubkey,
                    "--relay",
                    relay or "wss://YOUR-RELAY",
                ]
            )
        )
        return
    if not relay:
        raise ValueError(
            "release needs --relay or ENCLAVA_RELEASE_RELAY to publish "
            "(or --dry-run to only sign)"
        )
    asyncio.run(publish(event, signing_pubkey, relay))
    print(f"Published 8428 {event.id().to_hex()} to {relay}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    release = commands.add_parser("release", help="observe and sign a deployment")
    sign = commands.add_parser("sign", help="sign a pre-composed release")
    retry = commands.add_parser("publish", help="publish the saved signed artifact")
    release.add_argument(
        "--image", required=True, help="deployed image reference by digest"
    )
    release.add_argument(
        "--origin", required=True, help="canonical HTTPS origin to observe"
    )
    release.add_argument(
        "--builder-id", help="explicitly override the verified build run URL"
    )
    release.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    release.add_argument("--describe-json", help="reuse saved live describe JSON")
    release.add_argument("--enclava-bin", help="enclava CLI path")
    release.add_argument(
        "--dry-run", action="store_true", help="sign without publishing"
    )
    for sub in (release, retry):
        sub.add_argument(
            "--release-pubkey", help="expected signer (default: ENCLAVA_RELEASE_PUBKEY)"
        )
        sub.add_argument("--relay", help="relay URL (default: ENCLAVA_RELEASE_RELAY)")
    for sub in (release, sign):
        sub.add_argument("--not-after", type=int, help="v2 expiry in Unix seconds")
    sign.add_argument(
        "--platform-json", type=Path, help="pre-composed v2 platform profile"
    )
    sign.add_argument(
        "--legacy-v1", action="store_true", help="sign the retired v1 format"
    )
    args = parser.parse_args()

    if args.command == "release":
        try:
            release_command(args)
        except ValueError as error:
            raise SystemExit(f"error: {error}") from None
        return

    if args.command == "sign":
        pubkey = os.environ["ENCLAVA_RELEASE_PUBKEY"]
        if args.legacy_v1 and (args.platform_json or args.not_after is not None):
            parser.error(
                "--legacy-v1 cannot be combined with --platform-json or --not-after"
            )
        if not args.legacy_v1 and args.platform_json is None:
            parser.error("the v2 record requires --platform-json (or pass --legacy-v1)")
        platform = (
            _platform_from_file(args.platform_json) if args.platform_json else None
        )
        event = sign_release(
            os.environ["IMAGE_NAME"],
            os.environ["IMAGE_DIGEST"],
            pubkey,
            os.environ["ENCLAVA_RELEASE_NSEC"],
            platform=platform,
            not_after=args.not_after,
            legacy_v1=args.legacy_v1,
        )
        ARTIFACT.write_text(event.as_json() + "\n", encoding="utf-8")
    else:
        pubkey = args.release_pubkey or os.environ.get("ENCLAVA_RELEASE_PUBKEY")
        relay = args.relay or os.environ.get("ENCLAVA_RELEASE_RELAY")
        if not pubkey or not relay:
            parser.error(
                "publish requires a release pubkey and relay (flags or environment)"
            )
        event = Event.from_json(ARTIFACT.read_text(encoding="utf-8"))
        asyncio.run(publish(event, pubkey, relay))
        print(f"Acknowledged 8428: {event.id().to_hex()}")


if __name__ == "__main__":
    main()
