"""cTrader OAuth token refresh and GitHub Actions secret rotation helpers."""
from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

CTRADER_TOKEN_URL = "https://openapi.ctrader.com/apps/token"
GITHUB_API = "https://api.github.com"
REFRESH_SKEW_SECONDS = 300


class TokenRefreshError(RuntimeError):
    """Raised when token refresh or durable secret storage fails."""


def _read_json_response(request: urllib.request.Request, timeout: int = 20) -> dict[str, Any]:
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            payload = json.loads(raw.decode("utf-8")) if raw else {}
    except urllib.error.HTTPError as exc:
        # Do not include the request URL: cTrader OAuth query parameters contain secrets.
        raise TokenRefreshError(f"HTTP request failed with status {exc.code}.") from None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError):
        raise TokenRefreshError("HTTP request failed or returned invalid JSON.") from None
    if not isinstance(payload, dict):
        raise TokenRefreshError("The service returned an unexpected response.")
    return payload


def _github_headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "forex-agent-token-manager",
    }


def _github_json(method: str, url: str, token: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = _github_headers(token)
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    return _read_json_response(request)


def _encrypt_secret(public_key_b64: str, value: str) -> str:
    try:
        from nacl.public import PublicKey, SealedBox
        public_key = PublicKey(base64.b64decode(public_key_b64, validate=True))
        encrypted = SealedBox(public_key).encrypt(value.encode("utf-8"))
        return base64.b64encode(encrypted).decode("ascii")
    except Exception:
        raise TokenRefreshError("Could not encrypt a GitHub Actions secret; verify PyNaCl is installed.") from None


def _put_github_secret(repo: str, name: str, value: str, token: str, key_id: str, public_key: str) -> None:
    encrypted_value = _encrypt_secret(public_key, value)
    url = f"{GITHUB_API}/repos/{repo}/actions/secrets/{name}"
    body = {"encrypted_value": encrypted_value, "key_id": key_id}
    last_error: TokenRefreshError | None = None
    for attempt in range(3):
        try:
            _github_json("PUT", url, token, body)
            return
        except TokenRefreshError as exc:
            last_error = exc
            if attempt < 2:
                time.sleep(1 + attempt)
    raise TokenRefreshError(f"Could not save GitHub secret {name} after retries.") from last_error


def refresh_and_store_tokens(
    *, client_id: str, client_secret: str, refresh_token: str,
    github_token: str, repository: str,
) -> tuple[str, int]:
    """Rotate cTrader tokens and persist them with a retry-safe expiry marker."""
    # Preflight GitHub access and secret encryption before rotating cTrader tokens.
    key_data = _github_json("GET", f"{GITHUB_API}/repos/{repository}/actions/secrets/public-key", github_token)
    key_id = key_data.get("key_id")
    public_key = key_data.get("key")
    if not key_id or not public_key:
        raise TokenRefreshError("GitHub did not return the repository secrets public key.")
    _encrypt_secret(public_key, "preflight-check")

    # Mark the access token as needing refresh before consuming the one-time refresh token.
    # If a later write fails, the next workflow run will not trust an old access token.
    _put_github_secret(
        repository, "CTRADER_TOKEN_EXPIRES_AT", "0", github_token, key_id, public_key
    )
    # A durable marker prevents a later run from reusing the old single-use
    # refresh token if the OAuth response is lost after cTrader rotates it.
    _put_github_secret(
        repository, "CTRADER_TOKEN_REFRESH_IN_PROGRESS", "1",
        github_token, key_id, public_key,
    )

    query = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    })
    request = urllib.request.Request(
        f"{CTRADER_TOKEN_URL}?{query}", data=b"", method="POST",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    response = _read_json_response(request)
    access_token = response.get("accessToken")
    new_refresh_token = response.get("refreshToken")
    expires_in = response.get("expiresIn")
    if response.get("errorCode") or not access_token or not new_refresh_token:
        raise TokenRefreshError("cTrader rejected the token refresh or returned incomplete token data.")

    # The refresh token is single-use. If GitHub cannot persist its replacement,
    # the old token may already be invalid: stop and require re-authorization.
    try:
        _put_github_secret(
            repository, "CTRADER_REFRESH_TOKEN", new_refresh_token,
            github_token, key_id, public_key,
        )
    except TokenRefreshError:
        raise TokenRefreshError(
            "cTrader rotated the refresh token, but GitHub could not save the new one. "
            "Do not retry with the previous token; re-authorize the cTrader app and update both token secrets."
        ) from None

    # The replacement refresh token is now durable. Clear the in-progress
    # marker before subsequent writes; expiry=0 makes a later run refresh again
    # safely if saving the access token or expiry fails.
    try:
        _put_github_secret(
            repository, "CTRADER_TOKEN_REFRESH_IN_PROGRESS", "0",
            github_token, key_id, public_key,
        )
    except TokenRefreshError:
        raise TokenRefreshError(
            "The new refresh token was saved, but the recovery marker could not be cleared. "
            "Execution is blocked until the marker is checked."
        ) from None

    try:
        _put_github_secret(
            repository, "CTRADER_ACCESS_TOKEN", access_token,
            github_token, key_id, public_key,
        )
    except TokenRefreshError:
        raise TokenRefreshError(
            "The new refresh token was saved, but saving the access token failed. "
            "Expiry remains marked for refresh; the next run can retry using the saved refresh token."
        ) from None

    try:
        expires_in = int(expires_in)
    except (TypeError, ValueError):
        raise TokenRefreshError(
            "The new token pair was saved, but cTrader returned an invalid lifetime. "
            "Expiry remains marked for refresh; the next run can retry with the new refresh token."
        ) from None
    if expires_in <= 0:
        raise TokenRefreshError(
            "The new token pair was saved, but cTrader returned a non-positive lifetime. "
            "Expiry remains marked for refresh; the next run can retry with the new refresh token."
        )

    expires_at = int(time.time()) + expires_in
    try:
        _put_github_secret(
            repository, "CTRADER_TOKEN_EXPIRES_AT", str(expires_at),
            github_token, key_id, public_key,
        )
    except TokenRefreshError:
        raise TokenRefreshError(
            "Both new token values were saved, but saving the expiry failed. "
            "Expiry remains marked for refresh; the next run can retry using the saved refresh token."
        ) from None
    return access_token, expires_at


def refresh_if_needed(env: dict[str, str] | None = None, now: int | None = None) -> str:
    """Return a still-valid access token, or refresh and persist a new token pair."""
    values = os.environ if env is None else env
    access_token = values.get("CTRADER_ACCESS_TOKEN", "").strip()
    refresh_token = values.get("CTRADER_REFRESH_TOKEN", "").strip()
    expires_raw = values.get("CTRADER_TOKEN_EXPIRES_AT", "").strip()
    if values.get("CTRADER_TOKEN_REFRESH_IN_PROGRESS", "").strip() == "1":
        raise TokenRefreshError(
            "A previous cTrader refresh may have rotated the one-time token without saving its response. "
            "Automatic execution is blocked; re-authorize cTrader and verify the token secrets before resuming."
        )
    if not refresh_token:
        raise TokenRefreshError("CTRADER_REFRESH_TOKEN is missing.")
    current_time = int(time.time()) if now is None else int(now)
    try:
        expires_at = int(expires_raw)
    except (TypeError, ValueError):
        expires_at = 0
    # A future expiry is useful only when the corresponding access token exists.
    # If it is missing, force refresh instead of returning an unusable credential.
    if access_token and expires_at > current_time + REFRESH_SKEW_SECONDS:
        return access_token

    required = ("CTRADER_CLIENT_ID", "CTRADER_CLIENT_SECRET", "GH_SECRETS_TOKEN")
    missing = [name for name in required if not values.get(name, "").strip()]
    if missing:
        raise TokenRefreshError("Missing required environment configuration: " + ", ".join(missing))
    repository = values.get("GITHUB_REPOSITORY", "sameer1983abdo-cell/forex-agent").strip()
    new_access, _ = refresh_and_store_tokens(
        client_id=values["CTRADER_CLIENT_ID"].strip(),
        client_secret=values["CTRADER_CLIENT_SECRET"].strip(),
        refresh_token=refresh_token,
        github_token=values["GH_SECRETS_TOKEN"].strip(),
        repository=repository,
    )
    return new_access
