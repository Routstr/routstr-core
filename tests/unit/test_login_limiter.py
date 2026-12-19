import pytest
from starlette.datastructures import Address

from routstr.core.login_limiter import LoginLimiter, client_key, login_source_mode


def test_backoff_rounds_up_doubles_and_caps() -> None:
    now = 0.0
    limiter = LoginLimiter(clock=lambda: now)
    for _ in range(4):
        limiter.record_result("a", False)
        assert limiter.retry_after("a") is None
    for delay in (2, 4, 8, 16, 32, 64, 128, 256, 300, 300):
        limiter.record_result("a", False)
        now += 0.25
        assert limiter.retry_after("a") == delay
        now += delay - 0.25
        assert limiter.retry_after("a") is None


def test_failure_history_expires_after_one_hour_idle() -> None:
    now = 0.0
    limiter = LoginLimiter(clock=lambda: now)
    for _ in range(4):
        limiter.record_result("a", False)
    now += 3600
    limiter.record_result("a", False)
    assert limiter.retry_after("a") is None


def test_evicts_least_recent_failure_and_clears_on_success() -> None:
    limiter = LoginLimiter(clock=lambda: 0, max_tracked=2)
    for _ in range(5):
        limiter.record_result("a", False)
        limiter.record_result("b", False)
    limiter.record_result("c", False)
    assert limiter.retry_after("a") is None
    assert limiter.retry_after("b") == 2
    limiter.record_result("b", True)
    assert limiter.retry_after("b") is None


def test_client_key_normalizes_addresses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "")
    assert client_key(Address("2001:db8:1:2::1", 33)) == "2001:db8:1:2::/64"
    assert client_key(Address("2001:db8:1:2:ffff::9", 44)) == "2001:db8:1:2::/64"
    assert client_key(Address("::ffff:192.0.2.7", 33)) == "192.0.2.7"
    assert client_key(Address("192.0.2.7", 33)) == "192.0.2.7"
    assert client_key(Address("unknown", 33)) is None
    assert client_key(None) is None


def test_no_shared_fallback_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "*")
    assert login_source_mode() is None
    assert client_key(Address("192.0.2.7", 0)) is None
    limiter = LoginLimiter()
    for _ in range(5):
        limiter.record_result(None, False)
    assert limiter.retry_after(None) is None
