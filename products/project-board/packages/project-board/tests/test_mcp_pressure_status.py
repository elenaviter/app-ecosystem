"""A governed-MCP 429 (or a 503 that names its wait) keeps its status and wait.

Before, the MCP client classified it as an ordinary connection failure, so the
relay's pacing found no status, never paused the host, and retried the
endpoint as a transient fault (overload map, gap 6).
"""

from __future__ import annotations

from types import SimpleNamespace

from app_foundation.mcp.client import _retry_after_seconds, _safe_connection_error
from connection_hub.caller.remote_mcp import _connection_hub_error
from project_board.client.relay_pacing import HOST_QUIET_DEFAULT_SECONDS, rate_limit_wait


def _refused(status: int, retry_after: str | None = None) -> BaseException:
    error = RuntimeError("upstream body with private detail")
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    error.response = SimpleNamespace(status_code=status, headers=headers, text="secret")  # type: ignore[attr-defined]
    return ExceptionGroup("transport initialization failed", [error])


def _as_relay_sees_it(source: BaseException) -> BaseException:
    foundation = _safe_connection_error(source)
    try:
        try:
            raise foundation
        except Exception as exc:
            raise _connection_hub_error(exc) from exc
    except Exception as wrapped:
        return wrapped


def test_a_429_with_a_wait_is_named_and_paces_the_host_for_that_wait() -> None:
    error = _safe_connection_error(_refused(429, "3600"))
    assert error.code == "mcp_rate_limited"
    assert error.details == {"status": 429, "retry_after_seconds": 3600}
    assert "3600 s" in error.message and "secret" not in error.message
    seen = _as_relay_sees_it(_refused(429, "120"))
    assert seen.code == "mcp_rate_limited"
    assert "120 s" in str(seen)
    assert rate_limit_wait(seen) == 120.0


def test_a_429_without_a_wait_still_pauses_for_the_default_window() -> None:
    error = _safe_connection_error(_refused(429))
    assert error.code == "mcp_rate_limited"
    assert error.details == {"status": 429}
    assert rate_limit_wait(_as_relay_sees_it(_refused(429))) == HOST_QUIET_DEFAULT_SECONDS


def test_a_503_is_busy_only_when_it_names_a_wait() -> None:
    busy = _safe_connection_error(_refused(503, "30"))
    assert busy.code == "mcp_busy"
    assert busy.details == {"status": 503, "retry_after_seconds": 30}
    assert rate_limit_wait(_as_relay_sees_it(_refused(503, "30"))) == 30.0
    restart = _safe_connection_error(_refused(503))
    assert restart.code == "mcp_connection_failed"
    assert restart.details == {}
    assert rate_limit_wait(_as_relay_sees_it(_refused(503))) is None


def test_only_a_sane_retry_after_is_believed() -> None:
    assert _retry_after_seconds("60") == 60
    assert _retry_after_seconds(" 60 ") == 60
    assert _retry_after_seconds("") is None
    assert _retry_after_seconds(None) is None
    assert _retry_after_seconds("-5") is None
    assert _retry_after_seconds("1e9") is None
    assert _retry_after_seconds("٣٠") is None, "non-ASCII digits"
    assert _retry_after_seconds("9999999999") is None, "more than nine digits"
    assert _retry_after_seconds(str(8 * 24 * 3600)) is None, "past a week"
    assert _retry_after_seconds("Wed, 21 Oct 1970 07:28:00 GMT") == 0, "a past date means now"
    assert _retry_after_seconds("not a date") is None
    # a 429 with a bad header is still a 429, with the default window
    assert _safe_connection_error(_refused(429, "junk")).details == {"status": 429}


def test_authorization_and_plain_failures_are_unchanged() -> None:
    assert _safe_connection_error(_refused(401)).code == "mcp_authorization_rejected"
    assert _safe_connection_error(_refused(500, "30")).code == "mcp_connection_failed"
