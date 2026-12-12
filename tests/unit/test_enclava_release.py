import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from nostr_sdk import Event, Keys, RelayUrl

from scripts import enclava_release as release

IMAGE = "ghcr.io/routstr/core"
DIGEST = "sha256:" + "ab" * 32
BUILDER = "https://github.com/Routstr/routstr-core/actions/runs/123456789/attempts/2"
PLATFORM = {
    "measurement": "cd" * 48,
    "runtime_class": "enclava.genoa",
    "platform_release_version": "0.1.22",
    "attestation_proxy_digest": "sha256:" + "11" * 32,
    "caddy_digest": "sha256:" + "22" * 32,
    "policy_signing_pubkey": "33" * 32,
    "provenance_builder_id": BUILDER,
}


def write_platform(path: Path, value: object = None) -> Path:
    target = path / "platform.json"
    target.write_text(json.dumps(PLATFORM if value is None else value))
    return target


ORIGIN = "https://enclava.redsh1ft.com"
OBSERVED = {
    field: PLATFORM[field] for field in PLATFORM if field != "provenance_builder_id"
}


def describe_output(image_digest: str = DIGEST) -> dict:
    """The subset of `enclava describe <origin> --json` a release reads."""
    return {
        "historical": False,
        "target_origin": ORIGIN,
        "evidence_authenticity": {
            "certificate_chain_internally_consistent": True,
            "report_signature_verifies": True,
            "vcek_report_binding_verifies": True,
            "report_data_self_consistent": True,
            "workload_artifacts_internally_consistent": True,
            "live_context_matches_bundle": {
                "target_origin": True,
                "challenge_nonce": True,
                "tls_channel_leaf": True,
            },
        },
        "workload": {"image_digest": image_digest},
        "amd": {"measurement": OBSERVED["measurement"]},
        "platform": {
            "runtime_class": OBSERVED["runtime_class"],
            "platform_release_version": OBSERVED["platform_release_version"],
            "attestation_proxy_digest": OBSERVED["attestation_proxy_digest"],
            "caddy_digest": OBSERVED["caddy_digest"],
        },
        "observed_anchors": {
            "policy_signing_pubkey": OBSERVED["policy_signing_pubkey"]
        },
    }


def key_file(tmp_path: Path) -> tuple[Path, Keys]:
    keys = Keys.generate()
    path = tmp_path / "release.key"
    path.write_text(keys.secret_key().to_bech32() + "\n")
    return path, keys


def release_argv(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    key: Path,
    *extra: str,
    image: str = f"{IMAGE}@{DIGEST}",
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publisher",
            "release",
            "--image",
            image,
            "--origin",
            ORIGIN,
            "--key-file",
            str(key),
            *extra,
        ],
    )


def sign_argv(monkeypatch: pytest.MonkeyPatch, *extra: str) -> None:
    monkeypatch.setattr(sys, "argv", ["publisher", "sign", *extra])


def signed_event(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *extra: str
) -> tuple[Event, str, Keys]:
    keys = Keys.generate()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMAGE_NAME", IMAGE)
    monkeypatch.setenv("IMAGE_DIGEST", DIGEST)
    monkeypatch.setenv("ENCLAVA_RELEASE_PUBKEY", keys.public_key().to_hex())
    monkeypatch.setenv("ENCLAVA_RELEASE_NSEC", keys.secret_key().to_bech32())
    sign_argv(monkeypatch, *extra)
    release.main()
    raw = release.ARTIFACT.read_text()
    return Event.from_json(raw), raw, keys


def test_v2_release_artifact_is_the_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = write_platform(tmp_path)
    event, raw, keys = signed_event(
        monkeypatch, tmp_path, "--platform-json", str(platform)
    )
    assert event.verify() and event.kind().as_u16() == 8428
    assert event.author().to_hex() == keys.public_key().to_hex()
    assert json.loads(raw)["tags"] == []
    assert keys.secret_key().to_bech32() not in raw
    assert json.loads(event.content()) == {
        "schema": "routstr.enclava-image-release.v2",
        "scheme": "enclava-tee",
        "image": f"{IMAGE}@{DIGEST}",
        "image_digest": DIGEST,
        "platform": PLATFORM,
    }


def test_v2_record_accepts_not_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = write_platform(tmp_path)
    event, _, _ = signed_event(
        monkeypatch,
        tmp_path,
        "--platform-json",
        str(platform),
        "--not-after",
        "1790000000",
    )
    assert json.loads(event.content())["not_after"] == 1790000000


def test_legacy_v1_record_is_explicit_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event, raw, keys = signed_event(monkeypatch, tmp_path, "--legacy-v1")
    assert event.verify() and event.kind().as_u16() == 8428
    assert json.loads(raw)["tags"] == []
    assert keys.secret_key().to_bech32() not in raw
    assert json.loads(event.content()) == {
        "schema": "routstr.enclava-image-release.v1",
        "scheme": "enclava-tee",
        "image": f"{IMAGE}@{DIGEST}",
        "image_digest": DIGEST,
    }


def test_v2_requires_a_platform_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = Keys.generate()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMAGE_NAME", IMAGE)
    monkeypatch.setenv("IMAGE_DIGEST", DIGEST)
    monkeypatch.setenv("ENCLAVA_RELEASE_PUBKEY", keys.public_key().to_hex())
    monkeypatch.setenv("ENCLAVA_RELEASE_NSEC", keys.secret_key().to_bech32())
    sign_argv(monkeypatch)
    with pytest.raises(SystemExit):
        release.main()
    assert not release.ARTIFACT.exists()


def test_legacy_v1_refuses_platform_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = write_platform(tmp_path)
    keys = Keys.generate()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMAGE_NAME", IMAGE)
    monkeypatch.setenv("IMAGE_DIGEST", DIGEST)
    monkeypatch.setenv("ENCLAVA_RELEASE_PUBKEY", keys.public_key().to_hex())
    monkeypatch.setenv("ENCLAVA_RELEASE_NSEC", keys.secret_key().to_bech32())
    sign_argv(monkeypatch, "--legacy-v1", "--platform-json", str(platform))
    with pytest.raises(SystemExit):
        release.main()


@pytest.mark.parametrize(
    "case",
    [
        "missing",
        "extra",
        "measurement_short",
        "measurement_upper",
        "runtime_class",
        "platform_release_version",
        "proxy_digest",
        "caddy_digest",
        "policy_signing_pubkey",
        "builder",
        "not_string",
    ],
)
def test_v2_refuses_invalid_platform_profiles(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    value: dict[str, Any] = dict(PLATFORM)
    if case == "missing":
        del value["measurement"]
    elif case == "extra":
        value["policy"] = {}
    elif case == "measurement_short":
        value["measurement"] = "cd" * 47
    elif case == "measurement_upper":
        value["measurement"] = "CD" * 48
    elif case == "runtime_class":
        value["runtime_class"] = "Enclava Genoa"
    elif case == "platform_release_version":
        value["platform_release_version"] = ""
    elif case == "proxy_digest":
        value["attestation_proxy_digest"] = "sha256:nothex"
    elif case == "caddy_digest":
        value["caddy_digest"] = "sha256:" + "22" * 31
    elif case == "policy_signing_pubkey":
        value["policy_signing_pubkey"] = "33" * 33
    elif case == "builder":
        value["provenance_builder_id"] = "https://example.com/actions/runs/1/attempts/1"
    elif case == "not_string":
        value["measurement"] = 1234
    platform = write_platform(tmp_path, value)
    keys = Keys.generate()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMAGE_NAME", IMAGE)
    monkeypatch.setenv("IMAGE_DIGEST", DIGEST)
    monkeypatch.setenv("ENCLAVA_RELEASE_PUBKEY", keys.public_key().to_hex())
    monkeypatch.setenv("ENCLAVA_RELEASE_NSEC", keys.secret_key().to_bech32())
    sign_argv(monkeypatch, "--platform-json", str(platform))
    with pytest.raises(ValueError):
        release.main()
    assert not release.ARTIFACT.exists()


@pytest.mark.parametrize("not_after", [-1, release.MAX_NOT_AFTER + 1])
def test_v2_refuses_out_of_range_not_after(
    not_after: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    platform = write_platform(tmp_path)
    with pytest.raises(ValueError, match="not_after"):
        release.sign_release(
            IMAGE,
            DIGEST,
            Keys.generate().public_key().to_hex(),
            Keys.generate().secret_key().to_bech32(),
            platform=PLATFORM,
            not_after=not_after,
        )
    assert platform.exists()


def test_refuses_a_missing_platform_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = Keys.generate()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("IMAGE_NAME", IMAGE)
    monkeypatch.setenv("IMAGE_DIGEST", DIGEST)
    monkeypatch.setenv("ENCLAVA_RELEASE_PUBKEY", keys.public_key().to_hex())
    monkeypatch.setenv("ENCLAVA_RELEASE_NSEC", keys.secret_key().to_bech32())
    sign_argv(monkeypatch, "--platform-json", str(tmp_path / "absent.json"))
    with pytest.raises(ValueError, match="not found"):
        release.main()


@pytest.mark.parametrize("case", ["digest", "tag", "pin", "secret"])
def test_refuses_invalid_inputs(case: str) -> None:
    keys = Keys.generate()
    secret = "bad-secret" if case == "secret" else keys.secret_key().to_bech32()
    with pytest.raises(ValueError) as exc:
        release.sign_release(
            IMAGE + (":latest" if case == "tag" else ""),
            "latest" if case == "digest" else DIGEST,
            Keys.generate().public_key().to_hex()
            if case == "pin"
            else keys.public_key().to_hex(),
            secret,
            platform=PLATFORM,
        )
    assert secret not in str(exc.value)


@pytest.mark.parametrize("accepted", [True, False])
async def test_requires_relay_ack(
    accepted: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = Keys.generate()
    event = release.sign_release(
        IMAGE,
        DIGEST,
        keys.public_key().to_hex(),
        keys.secret_key().to_hex(),
        platform=PLATFORM,
    )
    url = "wss://relay.example"
    client = AsyncMock()
    client.send_event.return_value = SimpleNamespace(
        success=[RelayUrl.parse(url)] if accepted else [], failed={}
    )
    monkeypatch.setattr(release, "Client", lambda: client)
    if accepted:
        await release.publish(event, keys.public_key().to_hex(), url)
    else:
        with pytest.raises(RuntimeError, match="acknowledge"):
            await release.publish(event, keys.public_key().to_hex(), url)
    client.send_event.assert_awaited_once()
    client.shutdown.assert_awaited_once()


async def test_republish_rejects_untrusted_signer_and_tampering_before_network(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = Keys.generate()
    pubkey = keys.public_key().to_hex()
    event = release.sign_release(
        IMAGE,
        DIGEST,
        pubkey,
        keys.secret_key().to_hex(),
        platform=PLATFORM,
    )
    monkeypatch.setattr(
        release, "Client", lambda: pytest.fail("unexpected relay access")
    )
    url = "wss://relay.example"
    with pytest.raises(ValueError, match="configured signer"):
        await release.publish(event, Keys.generate().public_key().to_hex(), url)
    raw = json.loads(event.as_json())
    raw["content"] += " "
    with pytest.raises(ValueError, match="configured signer"):
        await release.publish(Event.from_json(json.dumps(raw)), pubkey, url)


def test_release_signs_the_observed_deployment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, keys = key_file(tmp_path)
    describe = tmp_path / "describe.json"
    describe.write_text(json.dumps(describe_output()))
    release_argv(
        monkeypatch,
        tmp_path,
        key,
        "--describe-json",
        str(describe),
        "--builder-id",
        BUILDER,
        "--dry-run",
    )
    release.main()
    raw = release.ARTIFACT.read_text()
    event = Event.from_json(raw)
    assert event.verify() and event.kind().as_u16() == 8428
    assert event.author().to_hex() == keys.public_key().to_hex()
    assert json.loads(event.content()) == {
        "schema": release.V2_SCHEMA,
        "scheme": release.SCHEME,
        "image": f"{IMAGE}@{DIGEST}",
        "image_digest": DIGEST,
        "platform": PLATFORM,
    }


def test_release_refuses_a_deployment_running_another_image(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = key_file(tmp_path)
    describe = tmp_path / "describe.json"
    describe.write_text(json.dumps(describe_output("sha256:" + "ef" * 32)))
    release_argv(
        monkeypatch,
        tmp_path,
        key,
        "--describe-json",
        str(describe),
        "--builder-id",
        BUILDER,
        "--dry-run",
    )
    with pytest.raises(SystemExit, match="not the image being released"):
        release.main()
    assert not release.ARTIFACT.exists()


def test_release_observes_with_the_local_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = key_file(tmp_path)
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(argv)
        return SimpleNamespace(
            returncode=0, stdout=json.dumps(describe_output()), stderr=""
        )

    monkeypatch.setattr(release.subprocess, "run", run)
    fake_cli = tmp_path / "enclava"
    fake_cli.write_text("#!/bin/sh\n")
    fake_cli.chmod(0o755)
    release_argv(
        monkeypatch,
        tmp_path,
        key,
        "--enclava-bin",
        str(fake_cli),
        "--builder-id",
        BUILDER,
        "--dry-run",
    )
    release.main()
    assert calls and calls[0] == [str(fake_cli), "describe", ORIGIN, "--json"]
    assert (
        json.loads(Event.from_json(release.ARTIFACT.read_text()).content())["platform"]
        == PLATFORM
    )


def test_release_reads_the_builder_from_the_image_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = key_file(tmp_path)
    describe = tmp_path / "describe.json"
    describe.write_text(json.dumps(describe_output()))
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> SimpleNamespace:
        calls.append(argv)
        payload = [
            {
                "verificationResult": {
                    "statement": {
                        "predicate": {
                            "runDetails": {"metadata": {"invocationId": BUILDER}}
                        }
                    }
                }
            }
        ]
        return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(release.subprocess, "run", run)
    monkeypatch.setenv("ENCLAVA_BUILDER_ID", BUILDER.replace("123456789", "2"))
    monkeypatch.setattr(release.shutil, "which", lambda _name: "/usr/bin/gh")
    release_argv(
        monkeypatch, tmp_path, key, "--describe-json", str(describe), "--dry-run"
    )
    release.main()
    assert calls[0][1:3] == ["attestation", "verify"]
    assert (
        calls[0][calls[0].index("--cert-identity") + 1]
        == "https://github.com/Routstr/routstr-core/.github/workflows/enclava-deploy.yml@refs/heads/main"
    )
    assert (
        json.loads(Event.from_json(release.ARTIFACT.read_text()).content())["platform"][
            "provenance_builder_id"
        ]
        == BUILDER
    )


def test_release_publishes_only_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, keys = key_file(tmp_path)
    describe = tmp_path / "describe.json"
    describe.write_text(json.dumps(describe_output()))
    published: list[tuple[Event, str, str]] = []

    async def fake_publish(event: Event, pubkey: str, relay: str) -> None:
        published.append((event, pubkey, relay))

    monkeypatch.setattr(release, "publish", fake_publish)
    release_argv(
        monkeypatch,
        tmp_path,
        key,
        "--describe-json",
        str(describe),
        "--builder-id",
        BUILDER,
        "--relay",
        "wss://relay.example",
    )
    release.main()
    assert len(published) == 1
    event, pubkey, relay = published[0]
    assert relay == "wss://relay.example"
    assert pubkey == keys.public_key().to_hex()
    assert event.verify()


def test_release_refuses_to_publish_without_a_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = key_file(tmp_path)
    describe = tmp_path / "describe.json"
    describe.write_text(json.dumps(describe_output()))
    monkeypatch.delenv("ENCLAVA_RELEASE_RELAY", raising=False)
    release_argv(
        monkeypatch,
        tmp_path,
        key,
        "--describe-json",
        str(describe),
        "--builder-id",
        BUILDER,
    )
    with pytest.raises(SystemExit, match="--relay"):
        release.main()
    assert (
        json.loads(Event.from_json(release.ARTIFACT.read_text()).content())["platform"]
        == PLATFORM
    )


def test_release_refuses_a_key_that_is_not_the_expected_signer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key, _ = key_file(tmp_path)
    describe = tmp_path / "describe.json"
    describe.write_text(json.dumps(describe_output()))
    release_argv(
        monkeypatch,
        tmp_path,
        key,
        "--describe-json",
        str(describe),
        "--builder-id",
        BUILDER,
        "--release-pubkey",
        Keys.generate().public_key().to_hex(),
        "--dry-run",
    )
    with pytest.raises(SystemExit, match="not the expected"):
        release.main()
    assert not release.ARTIFACT.exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("historical", True),
        ("target_origin", "https://other.example"),
        ("evidence_authenticity.report_signature_verifies", False),
        ("evidence_authenticity.live_context_matches_bundle.tls_channel_leaf", False),
        ("evidence_authenticity.live_context_matches_bundle", None),
    ],
)
def test_refuses_unbound_observation(field: str, value: object) -> None:
    data = describe_output()
    obj = data
    *parents, key = field.split(".")
    for part in parents:
        obj = obj[part]
    obj[key] = value
    with pytest.raises(ValueError):
        release.prepare_release(
            f"{IMAGE}@{DIGEST}", ORIGIN, describe=data, builder_id=BUILDER
        )


@pytest.mark.parametrize(
    "argv", [["publish", "--dry-run"], ["sign", "--image", f"{IMAGE}@{DIGEST}"]]
)
def test_refuses_unsupported_flags(
    argv: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys, "argv", ["publisher", *argv])
    with pytest.raises(SystemExit) as exc:
        release.main()
    assert exc.value.code == 2


def test_publish_uses_exact_artifact_and_explicit_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event, raw, keys = signed_event(
        monkeypatch, tmp_path, "--platform-json", str(write_platform(tmp_path))
    )
    pubkey = keys.public_key().to_hex()
    monkeypatch.setenv("ENCLAVA_RELEASE_PUBKEY", "00" * 32)
    monkeypatch.setenv("ENCLAVA_RELEASE_RELAY", "wss://old.example")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "publisher",
            "publish",
            "--release-pubkey",
            pubkey,
            "--relay",
            "wss://new.example",
        ],
    )
    sender = AsyncMock()
    monkeypatch.setattr(release, "publish", sender)
    release.main()
    sender.assert_awaited_once()
    call = sender.await_args
    assert call is not None
    saved, signer, relay = call.args
    assert saved.id().to_hex() == event.id().to_hex()
    assert (signer, relay) == (pubkey, "wss://new.example")
    assert release.ARTIFACT.read_text() == raw
