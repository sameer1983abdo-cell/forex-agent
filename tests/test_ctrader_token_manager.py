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

    def test_refreshes_when_access_token_is_missing_even_if_expiry_is_future(self):
        env = {
            "CTRADER_REFRESH_TOKEN": "old-refresh",
            "CTRADER_TOKEN_EXPIRES_AT": "9999",
            "CTRADER_CLIENT_ID": "client-id",
            "CTRADER_CLIENT_SECRET": "client-secret",
            "GH_SECRETS_TOKEN": "github-token",
            "GITHUB_REPOSITORY": "owner/repo",
        }
        with patch.object(
            manager, "refresh_and_store_tokens", return_value=("new-access", 99999)
        ) as refresh:
            self.assertEqual(manager.refresh_if_needed(env, now=1000), "new-access")
            refresh.assert_called_once()

    def test_requires_refresh_token_even_when_access_token_exists(self):
        env = {
            "CTRADER_ACCESS_TOKEN": "old-access",
            "CTRADER_TOKEN_EXPIRES_AT": "9999",
        }
        with self.assertRaisesRegex(manager.TokenRefreshError, "CTRADER_REFRESH_TOKEN"):
            manager.refresh_if_needed(env, now=1000)


class TokenRotationTests(unittest.TestCase):
    def _mock_refresh_response(self):
        def fake_read_json(request, timeout=20):
            if "openapi.ctrader.com/apps/token" in request.full_url:
                return {
                    "accessToken": "new-access",
                    "refreshToken": "new-refresh",
                    "expiresIn": 3600,
                    "errorCode": None,
                }
            return {"key_id": "key-id", "key": "public-key"}
        return fake_read_json

    def _run_rotation(self, put_side_effect=None):
        calls = []
        with (
            patch.object(manager, "_read_json_response", side_effect=self._mock_refresh_response()),
            patch.object(manager, "_put_github_secret", side_effect=put_side_effect or (
                lambda repo, name, value, token, key_id, public_key: calls.append((name, value))
            )) as put_secret,
            patch.object(manager, "_encrypt_secret", return_value="encrypted") as encrypt,
            patch.object(manager.time, "time", return_value=1000),
        ):
            result = manager.refresh_and_store_tokens(
                client_id="id",
                client_secret="secret",
                refresh_token="old-refresh",
                github_token="gh-token",
                repository="owner/repo",
            )
        return result, calls, put_secret, encrypt

    def test_github_204_empty_response_is_accepted(self):
        response = MagicMock()
        response.__enter__.return_value.read.return_value = b""
        with patch.object(manager.urllib.request, "urlopen", return_value=response):
            result = manager._read_json_response(
                manager.urllib.request.Request("https://api.github.com/example")
            )
        self.assertEqual(result, {})

    def test_rotates_with_expiry_invalidated_until_all_values_are_saved(self):
        (access, expiry), calls, _, encrypt = self._run_rotation()
        self.assertEqual(access, "new-access")
        self.assertEqual(expiry, 4600)
        encrypt.assert_called_once_with("public-key", "preflight-check")
        self.assertEqual(
            [name for name, _ in calls],
            [
                "CTRADER_TOKEN_EXPIRES_AT",
                "CTRADER_REFRESH_TOKEN",
                "CTRADER_ACCESS_TOKEN",
                "CTRADER_TOKEN_EXPIRES_AT",
            ],
        )
        self.assertEqual(calls[0], ("CTRADER_TOKEN_EXPIRES_AT", "0"))
        self.assertEqual(calls[-1], ("CTRADER_TOKEN_EXPIRES_AT", "4600"))

    def test_failure_saving_refresh_token_warns_old_token_must_not_be_reused(self):
        def fail_refresh(repo, name, value, token, key_id, public_key):
            if name == "CTRADER_REFRESH_TOKEN":
                raise manager.TokenRefreshError("simulated storage failure")

        with self.assertRaisesRegex(manager.TokenRefreshError, "Do not retry with the previous token"):
            self._run_rotation(put_side_effect=fail_refresh)

    def test_failure_saving_access_token_leaves_expiry_invalidated(self):
        calls = []

        def fail_access(repo, name, value, token, key_id, public_key):
            calls.append((name, value))
            if name == "CTRADER_ACCESS_TOKEN":
                raise manager.TokenRefreshError("simulated storage failure")

        with self.assertRaisesRegex(manager.TokenRefreshError, "next run can retry"):
            self._run_rotation(put_side_effect=fail_access)
        self.assertEqual(
            [name for name, _ in calls],
            ["CTRADER_TOKEN_EXPIRES_AT", "CTRADER_REFRESH_TOKEN", "CTRADER_ACCESS_TOKEN"],
        )
        self.assertEqual(calls[0], ("CTRADER_TOKEN_EXPIRES_AT", "0"))

    def test_failure_saving_expiry_leaves_expiry_invalidated(self):
        calls = []

        def fail_final_expiry(repo, name, value, token, key_id, public_key):
            calls.append((name, value))
            if name == "CTRADER_TOKEN_EXPIRES_AT" and value != "0":
                raise manager.TokenRefreshError("simulated storage failure")

        with self.assertRaisesRegex(manager.TokenRefreshError, "next run can retry"):
            self._run_rotation(put_side_effect=fail_final_expiry)
        self.assertEqual(
            calls,
            [
                ("CTRADER_TOKEN_EXPIRES_AT", "0"),
                ("CTRADER_REFRESH_TOKEN", "new-refresh"),
                ("CTRADER_ACCESS_TOKEN", "new-access"),
                ("CTRADER_TOKEN_EXPIRES_AT", "4600"),
            ],
        )

    def test_rejects_error_response_without_persisting_rotated_tokens(self):
        with (
            patch.object(
                manager,
                "_read_json_response",
                side_effect=[
                    {"key_id": "key-id", "key": "public-key"},
                    {"errorCode": "invalid_grant"},
                ],
            ),
            patch.object(manager, "_encrypt_secret", return_value="encrypted"),
            patch.object(manager, "_put_github_secret") as put_secret,
        ):
            with self.assertRaises(manager.TokenRefreshError):
                manager.refresh_and_store_tokens(
                    client_id="id",
                    client_secret="secret",
                    refresh_token="old-refresh",
                    github_token="gh-token",
                    repository="owner/repo",
                )
            # The only write is the fail-safe expiry marker; no token secret is stored.
            put_secret.assert_called_once_with(
                "owner/repo", "CTRADER_TOKEN_EXPIRES_AT", "0",
                "gh-token", "key-id", "public-key",
            )


if __name__ == "__main__":
    unittest.main()
