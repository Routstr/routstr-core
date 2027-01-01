"""The node never announces endpoints other users cannot reach."""

import pytest

from routstr.core.settings import settings
from routstr.nostr import analytics, listing


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://10.0.0.5",
        "http://192.168.1.10:8000",
        "http://[::1]:8000",
        "http://169.254.1.1",
        "http://node.localhost",
    ],
)
def test_unroutable_urls_are_not_announced(
    url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "http_url", url)
    monkeypatch.setattr(settings, "onion_url", "")
    monkeypatch.setattr(settings, "fips_url", "")
    monkeypatch.setattr(listing, "discover_onion_url_from_tor", lambda: None)
    assert listing._resolve_endpoint_urls() == []


def test_public_url_is_announced(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "http_url", "https://node.example.com")
    monkeypatch.setattr(settings, "onion_url", "")
    monkeypatch.setattr(settings, "fips_url", "")
    monkeypatch.setattr(listing, "discover_onion_url_from_tor", lambda: None)
    assert listing._resolve_endpoint_urls() == ["https://node.example.com"]


@pytest.mark.parametrize(
    "configured, expected",
    [
        ("http://abc123.fips", "http://abc123.fips"),
        ("https://abc123.fips", "https://abc123.fips"),
        ("abc123.fips", "http://abc123.fips"),
        ("http://[fd00::1].fips:8080", "http://[fd00::1].fips:8080"),
    ],
)
def test_fips_url_is_announced(
    configured: str, expected: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "http_url", "")
    monkeypatch.setattr(settings, "onion_url", "")
    monkeypatch.setattr(settings, "fips_url", configured)
    monkeypatch.setattr(listing, "discover_onion_url_from_tor", lambda: None)
    assert listing._resolve_endpoint_urls() == [expected]
    assert analytics._resolve_endpoint_urls() == [expected]
