"""Sign or publish a public Enclava image release record (no application startup)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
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

# Unix seconds through the last second of year 9999, matching the SDK. In
# particular, milliseconds from Date.now() are refused rather than read as
# tens of thousands of years.
MAX_NOT_AFTER = 253402300799


def validate_platform(value: Any) -> dict[str, str]:
    """Validate the platform profile exactly as the SDK does; return a copy."""
    if not isinstance(value, dict):
        raise ValueError("platform profile must be a JSON object")
    missing = sorted(set(PLATFORM_FIELDS) - set(value))
    if missing:
        raise ValueError(f"platform profile is missing: {', '.join(missing)}")
    extra = sorted(set(value) - set(PLATFORM_FIELDS))
    if extra:
        raise ValueError(f"platform profile has unknown fields: {', '.join(extra)}")
    for field, pattern in PLATFORM_FIELDS.items():
        item = value[field]
        if not isinstance(item, str) or not re.fullmatch(pattern, item):
            raise ValueError(f"invalid platform.{field}")
    return {field: value[field] for field in PLATFORM_FIELDS}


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


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["sign", "publish"])
    parser.add_argument(
        "--platform-json",
        type=Path,
        help="observed platform profile (required for the v2 record, the default)",
    )
    parser.add_argument(
        "--not-after",
        type=int,
        help="optional expiry for the v2 record, integer Unix seconds",
    )
    parser.add_argument(
        "--legacy-v1",
        action="store_true",
        help="emit the retired v1 record instead of v2 (explicit only)",
    )
    args = parser.parse_args()
    pubkey = os.environ["ENCLAVA_RELEASE_PUBKEY"]
    if args.command == "sign":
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
        event = Event.from_json(ARTIFACT.read_text(encoding="utf-8"))
        asyncio.run(publish(event, pubkey, os.environ["ENCLAVA_RELEASE_RELAY"]))
        print(f"Acknowledged 8428: {event.id().to_hex()}")


if __name__ == "__main__":
    main()
