from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import SQLModel, select
from sqlmodel.ext.asyncio.session import AsyncSession

from routstr.core.db import UpstreamProviderRow
from routstr.upstream import XAIUpstreamProvider, upstream_provider_classes
from routstr.upstream.helpers import (
    _ENV_PROVIDER_MAPPINGS,
    _instantiate_provider,
    _seed_providers_from_settings,
)


class _SettingsStub:
    chat_completions_api_version: str | None = None
    upstream_base_url: str | None = None
    upstream_api_key: str = ""


def _clear_provider_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for env_key, _, _, _ in _ENV_PROVIDER_MAPPINGS:
        monkeypatch.delenv(env_key, raising=False)
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    monkeypatch.delenv("OLLAMA_API_KEY", raising=False)


def test_every_env_mapping_matches_registered_provider_with_default_base_url() -> None:
    provider_classes_by_type = {
        cls.provider_type: cls for cls in upstream_provider_classes
    }

    assert _ENV_PROVIDER_MAPPINGS
    seen_env_keys: set[str] = set()
    seen_provider_types: set[str] = set()

    for env_key, provider_type, _, _ in _ENV_PROVIDER_MAPPINGS:
        assert env_key not in seen_env_keys, f"Duplicate env key: {env_key}"
        seen_env_keys.add(env_key)

        assert provider_type not in seen_provider_types, (
            f"Duplicate provider_type: {provider_type}"
        )
        seen_provider_types.add(provider_type)

        assert provider_type in provider_classes_by_type, (
            f"{env_key} maps to unregistered provider_type {provider_type!r}"
        )
        provider_class = provider_classes_by_type[provider_type]
        assert isinstance(provider_class.default_base_url, str) and (
            provider_class.default_base_url.strip() != ""
        ), (
            f"{provider_class.__name__} ({provider_type!r}) must define a "
            "non-empty default_base_url for env seeding"
        )


@pytest.mark.asyncio
async def test_xai_api_key_seeds_x_ai_row_and_instantiates_xai_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv("XAI_API_KEY", "xai-test-key")

    async with AsyncSession(engine) as session:
        await _seed_providers_from_settings(session, _SettingsStub())  # type: ignore[arg-type]
        await session.commit()

        result = await session.exec(select(UpstreamProviderRow))
        rows: list[UpstreamProviderRow] = list(result.all())

    assert len(rows) == 1
    row = rows[0]
    assert row.provider_type == "x-ai"
    assert row.slug == "x-ai"
    assert row.base_url == XAIUpstreamProvider.default_base_url
    assert row.api_key == "xai-test-key"
    assert row.enabled is True

    provider = _instantiate_provider(row)
    assert isinstance(provider, XAIUpstreamProvider)
    assert provider.api_key == "xai-test-key"
    assert provider.base_url == XAIUpstreamProvider.default_base_url
    assert provider.db_id == row.id

    await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("env_key", "expected_provider_type"),
    [
        (env_key, provider_type)
        for env_key, provider_type, _, _ in _ENV_PROVIDER_MAPPINGS
    ],
)
async def test_each_mapped_env_key_seeds_and_instantiates_provider(
    monkeypatch: pytest.MonkeyPatch,
    env_key: str,
    expected_provider_type: str,
) -> None:
    provider_classes_by_type = {
        cls.provider_type: cls for cls in upstream_provider_classes
    }
    expected_class = provider_classes_by_type[expected_provider_type]

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)

    _clear_provider_env(monkeypatch)
    monkeypatch.setenv(env_key, f"test-key-for-{expected_provider_type}")

    async with AsyncSession(engine) as session:
        await _seed_providers_from_settings(session, _SettingsStub())  # type: ignore[arg-type]
        await session.commit()

        result = await session.exec(select(UpstreamProviderRow))
        rows: list[UpstreamProviderRow] = list(result.all())

    assert len(rows) == 1
    row = rows[0]
    assert row.provider_type == expected_provider_type
    assert row.base_url == expected_class.default_base_url
    assert row.api_key == f"test-key-for-{expected_provider_type}"

    provider = _instantiate_provider(row)
    assert isinstance(provider, expected_class)
    assert provider.db_id == row.id

    await engine.dispose()
