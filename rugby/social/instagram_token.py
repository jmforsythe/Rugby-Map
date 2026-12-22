"""Mint a 60-day Instagram Login token without the dashboard's token generator.

Reads ``IG_APP_ID`` and ``IG_APP_SECRET`` (the Instagram app ID and secret from the
app's "API setup with Instagram login" page). The redirect URL must be listed under
"Business login settings" → "OAuth redirect URIs" exactly as passed here.

1. Prints the authorize URL; open it, approve, and you land on the redirect URL.
2. Asks for the URL you landed on (or just its ``code``), exchanges it for a
   short-lived token, then for a long-lived one.
3. Writes only the long-lived token to stdout, so it can be piped straight into
   the secret without appearing on screen::

    python -m rugby.social.instagram_token | gh secret set IG_ACCESS_TOKEN --env social

The code is single-use and expires after about an hour.
"""

from __future__ import annotations

import argparse
import os
import sys
from urllib.parse import parse_qs, urlencode, urlparse

import requests

AUTHORIZE_URL = "https://www.instagram.com/oauth/authorize"
SHORT_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
LONG_TOKEN_URL = "https://graph.instagram.com/access_token"
DEFAULT_REDIRECT_URI = "https://rugbyunionmap.uk/"
SCOPES = ("instagram_business_basic", "instagram_business_content_publish")
HTTP_TIMEOUT = 30


def _require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"{name} is not set")
    return value


def _err(message: str) -> None:
    print(message, file=sys.stderr)


def authorize_url(app_id: str, redirect_uri: str) -> str:
    query = urlencode(
        {
            "client_id": app_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": ",".join(SCOPES),
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def extract_code(pasted: str) -> str:
    """Accept the full redirect URL or the bare code; drop Instagram's trailing ``#_``."""
    pasted = pasted.strip()
    if pasted.startswith("http"):
        codes = parse_qs(urlparse(pasted).query).get("code")
        if not codes:
            raise SystemExit("No code= parameter in that URL")
        pasted = codes[0]
    code = pasted.removesuffix("#_").strip()
    if not code:
        raise SystemExit("Empty code")
    return code


def _json_or_exit(resp: requests.Response, step: str) -> dict:
    # Never echo the request itself: the secret and tokens travel in its body/query.
    try:
        body = resp.json()
    except ValueError:
        body = {"raw": resp.text[:300]}
    if not resp.ok or "error" in body or "error_type" in body:
        detail = body.get("error_message") or body.get("error") or body
        raise SystemExit(f"{step} failed (HTTP {resp.status_code}): {detail}")
    return body


def exchange_code(
    code: str, app_id: str, app_secret: str, redirect_uri: str, session: requests.Session
) -> str:
    resp = session.post(
        SHORT_TOKEN_URL,
        data={
            "client_id": app_id,
            "client_secret": app_secret,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
            "code": code,
        },
        timeout=HTTP_TIMEOUT,
    )
    body = _json_or_exit(resp, "Code exchange")
    token = body.get("access_token")
    if not token:
        raise SystemExit("Code exchange returned no access_token")
    _err(f"Got short-lived token for Instagram user {body.get('user_id', '?')}")
    return token


def long_lived_token(
    short_token: str, app_secret: str, session: requests.Session
) -> tuple[str, int]:
    resp = session.get(
        LONG_TOKEN_URL,
        params={
            "grant_type": "ig_exchange_token",
            "client_secret": app_secret,
            "access_token": short_token,
        },
        timeout=HTTP_TIMEOUT,
    )
    body = _json_or_exit(resp, "Long-lived exchange")
    token = body.get("access_token")
    if not token:
        raise SystemExit("Long-lived exchange returned no access_token")
    return token, int(body.get("expires_in", 0))


def main() -> None:
    parser = argparse.ArgumentParser(description="Mint a long-lived Instagram Login token")
    parser.add_argument(
        "--redirect-uri",
        default=DEFAULT_REDIRECT_URI,
        help=f"Must match the app's OAuth redirect URIs exactly (default: {DEFAULT_REDIRECT_URI})",
    )
    args = parser.parse_args()

    app_id = _require_env("IG_APP_ID")
    app_secret = _require_env("IG_APP_SECRET")

    _err("Open this URL, approve access, then copy the address you land on:\n")
    _err(f"  {authorize_url(app_id, args.redirect_uri)}\n")
    sys.stderr.write("Paste the redirect URL (or code): ")
    sys.stderr.flush()
    code = extract_code(sys.stdin.readline())

    with requests.Session() as session:
        short_token = exchange_code(code, app_id, app_secret, args.redirect_uri, session)
        token, expires_in = long_lived_token(short_token, app_secret, session)

    _err(f"Long-lived token valid for {expires_in // 86400} days")
    if sys.stdout.isatty():
        _err(
            "Token printed below; pipe into `gh secret set IG_ACCESS_TOKEN --env social` next time."
        )
    print(token)


if __name__ == "__main__":
    main()
