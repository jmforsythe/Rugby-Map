from __future__ import annotations

from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse

import pytest

from rugby.social.instagram_token import (
    authorize_url,
    exchange_code,
    extract_code,
    long_lived_token,
)


def _resp(status: int, body: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status
    resp.ok = 200 <= status < 300
    resp.json.return_value = body
    return resp


def test_authorize_url_has_scopes_and_redirect() -> None:
    query = parse_qs(urlparse(authorize_url("123", "https://example.com/")).query)
    assert query["client_id"] == ["123"]
    assert query["redirect_uri"] == ["https://example.com/"]
    assert query["response_type"] == ["code"]
    assert "instagram_business_content_publish" in query["scope"][0]


@pytest.mark.parametrize(
    "pasted",
    [
        "https://rugbyunionmap.uk/?code=ABC123#_",
        "https://rugbyunionmap.uk/?code=ABC123",
        "ABC123#_",
        "  ABC123\n",
    ],
)
def test_extract_code(pasted: str) -> None:
    assert extract_code(pasted) == "ABC123"


def test_extract_code_rejects_url_without_code() -> None:
    with pytest.raises(SystemExit):
        extract_code("https://rugbyunionmap.uk/?error=access_denied")


def test_exchange_then_long_lived() -> None:
    session = MagicMock()
    session.post.return_value = _resp(200, {"access_token": "short", "user_id": 42})
    session.get.return_value = _resp(200, {"access_token": "long", "expires_in": 5184000})

    short = exchange_code("ABC", "id", "secret", "https://example.com/", session)
    token, expires_in = long_lived_token(short, "secret", session)

    assert (short, token, expires_in) == ("short", "long", 5184000)
    assert session.post.call_args.kwargs["data"]["code"] == "ABC"
    assert session.get.call_args.kwargs["params"]["access_token"] == "short"


def test_exchange_error_does_not_leak_secret() -> None:
    session = MagicMock()
    session.post.return_value = _resp(
        400, {"error_type": "OAuthException", "error_message": "Invalid redirect_uri"}
    )
    with pytest.raises(SystemExit) as exc:
        exchange_code("ABC", "id", "topsecret", "https://example.com/", session)
    assert "Invalid redirect_uri" in str(exc.value)
    assert "topsecret" not in str(exc.value)
