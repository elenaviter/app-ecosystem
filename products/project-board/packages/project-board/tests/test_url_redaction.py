"""URL redaction keeps scheme, host and port, never a URL's userinfo, path or query."""

from __future__ import annotations

import pytest

from project_board.client.url_redaction import MAX_ERROR_CHARS, redact


@pytest.mark.parametrize(
    ("text", "want"),
    [
        ("fetch https://user:s3cret@proxy.example:8080/x failed", "fetch https://proxy.example:8080/… failed"),
        ("fetch http://user@proxy.example/x failed", "fetch http://proxy.example/… failed"),
        ("via http://a:b@c@proxy.example:3128", "via http://proxy.example:3128/…"),
        ("see https://host.example/a@b/c?token=x", "see https://host.example/…"),
        ("see https://host.example?sig=a@b", "see https://host.example/…"),
        ("https://u:p@host.example?sig=x", "https://host.example/…"),
        ("plain text with user@example.com", "plain text with user@example.com"),
        ("two: https://u:p@a.example/x and s3://b.example/k?x=1", "two: https://a.example/… and s3://b.example/…"),
    ],
)
def test_redact_keeps_the_host_and_drops_userinfo_path_and_query(text: str, want: str) -> None:
    assert redact(text) == want


def test_redact_bounds_the_message() -> None:
    assert len(redact("x" * (MAX_ERROR_CHARS + 50))) == MAX_ERROR_CHARS
