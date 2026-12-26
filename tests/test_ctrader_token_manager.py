import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

import ctrader_token_manager as manager


class RefreshDecisionTests(unittest.TestCase):
    def test_keeps_token_when_expiry_is_more_than_five_minutes_away(self):
        env = {
            "CTRADER_ACCESS_TOKEN": "access-placeholder",
            "CTRADER_REFRESH_TOKEN": "refresh-placeholder",
            "CTRADER_TOKEN_EXPIRES_AT": "2000",
        }
        self.assertEqual(manager.refresh_if_needed(env, now=1000), "access-placeholder")

    def test_requires_refresh_credentials_when_expiry_missing(self):
        env = {
            "CTRADER_ACCESS_TOKEN": "access-placeholder",
            "CTRADER_REFRESH_TOKEN": "refresh-placeholder",
        }
        with self.assertRaises(manager.TokenRefreshError):
            manager.refresh_if_needed(env, now=1000)

    def test_refreshes_when_expiry_is_near(self):
        env = {
            "CTRADER_ACCESS_TOKEN": "old-access",
            "CTRADER_REFRESH_TOKEN": "old-refresh",
            "CTRADER_TOKEN_EXPIRES_AT": "1200",
            "CTRADER_CLIENT_ID": "client-id",
            "CTRADER_CLIENT_SECRET": "client-secret",
            "GH_SECRETS_TOKEN": "github-token",
            "GITHUB_REPOSITORY": "owner/repo",
        }
        with patch.object(
            manager, "refresh_and_store_tokens", return_value=("new-access", 9999)
        ) as refresh:
            self.assertEqual(manager.refresh_if_needed(env, now=1000), "new-access")
            refresh.assert_called_once()


class TokenRotationTests(unittest.TestCase):
    def test_github_204_empty_response_is_accepted(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b""
        with patch.object(manager.urllib.request, "urlopen", return_value=response):
            result = manager._read_json_response(
                manager.urllib.request.Request("https://api.github.com/example")
            )
        self.assertEqual(result, {})

    def test_rotates_and_persists_refresh_before_access_and_expiry(self):
        calls = []

        def fake_read_json(request, timeout=20):
            calls.append((request.method, request.full_url))
            if "openapi.ctrader.com/apps/token" in request.full_url:
                return {
                    "accessToken": "new-access",
                    "refreshToken": "new-refresh",
                    "expiresIn": 3600,
                    "errorCode": None,
                }
            return {"key_id": "key-id", "key": "public-key"}

        def fake_put(repo, name, value, token, key_id, public_key):
            calls.append(("PUT_SECRET", name, value))

        with (
            patch.object(manager, "_read_json_response", side_effect=fake_read_json),
            patch.object(manager, "_put_github_secret", side_effect=fake_put),
            patch.object(manager, "_encrypt_secret", return_value="encrypted") as encrypt,
            patch.object(manager.time, "time", return_value=1000),
        ):
            access, expiry = manager.refresh_and_store_tokens(
                client_id="id",
                client_secret="secret",
                refresh_token="old-refresh",
                github_token="gh-token",
                repository="owner/repo",
            )

        self.assertEqual(access, "new-access")
        self.assertEqual(expiry, 4600)
        self.assertIn(
            "api.github.com/repos/owner/repo/actions/secrets/public-key",
            calls[0][1],
        )
        self.assertIn("openapi.ctrader.com/apps/token", calls[1][1])
        encrypt.assert_called_once_with("public-key", "preflight-check")
        self.assertEqual(
            [c[1] for c in calls if c[0] == "PUT_SECRET"],
            [
                "CTRADER_REFRESH_TOKEN",
                "CTRADER_ACCESS_TOKEN",
                "CTRADER_TOKEN_EXPIRES_AT",
            ],
        )

    def test_rejects_error_response_without_persisting_secrets(self):
        with (
            patch.object(
                manager,
                "_read_json_response",
                return_value={"key_id": "key-id", "key": "public-key"},
            ) as read_json,
            patch.object(manager, "_encrypt_secret", return_value="encrypted"),
            patch.object(manager, "_put_github_secret") as put_secret,
        ):
            read_json.side_effect = [
                {"key_id": "key-id", "key": "public-key"},
                {"errorCode": "invalid_grant"},
            ]
            with self.assertRaises(manager.TokenRefreshError):
                manager.refresh_and_store_tokens(
                    client_id="id",
                    client_secret="secret",
                    refresh_token="old-refresh",
                    github_token="gh-token",
                    repository="owner/repo",
                )
            put_secret.assert_not_called()


if __name__ == "__main__":
    unittest.main()
