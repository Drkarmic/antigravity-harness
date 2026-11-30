"""Antigravity local quota parser/formatter tests (no network, no credentials)."""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.antigravity_usage import (  # noqa: E402
    AntigravityUsageError,
    format_antigravity_usage,
    parse_available_models,
    parse_credential_blob,
    parse_quota_summary,
    parse_user_quota,
    redact_secrets,
)

NOW = datetime(2026, 11, 30, 9, 47, 46, tzinfo=timezone.utc)

SUMMARY = {
    "groups": [
        {
            "displayName": "Gemini Models",
            "description": "Models within this group: Gemini 3.8 Flash",
            "buckets": [
                {
                    "bucketId": "gemini-weekly",
                    "displayName": "Weekly Limit Remaining",
                    "window": "weekly",
                    "resetTime": "2026-12-03T11:18:41Z",
                    "remainingFraction": 0.13256483,
                    "description": "You have used some of your weekly limit.",
                },
                {
                    "bucketId": "gemini-5h",
                    "displayName": "Five Hour Limit Remaining",
                    "window": "5h",
                    "resetTime": "2026-11-30T14:42:46Z",
                    "remainingFraction": 1,
                },
            ],
        },
        {
            "displayName": "Claude and GPT models",
            "description": "Models within this group: Claude Sonnet 4.6, Claude Opus 4.6, GPT-OSS 120B",
            "buckets": [
                {
                    "bucketId": "3p-weekly",
                    "displayName": "Weekly Limit Remaining",
                    "window": "weekly",
                    "resetTime": "2026-12-03T12:22:13Z",
                    "remainingFraction": 0,
                    "description": "You have hit your weekly limit.",
                },
                {
                    "bucketId": "3p-5h",
                    "displayName": "Five Hour Limit Remaining",
                    "window": "5h",
                    "resetTime": "2026-11-30T14:42:46Z",
                    "remainingFraction": 1,
                    "disabled": True,
                },
            ],
        },
    ],
    "description": "Within each group, models share a weekly limit and a 5-hour limit.",
}


class QuotaSummaryParseTest(unittest.TestCase):
    def test_parse_real_shape(self) -> None:
        usage = parse_quota_summary(SUMMARY, account="mi***@gmail.com", captured_at="2026-11-30 09:47:46 UTC")
        self.assertEqual(len(usage.groups), 2)
        gemini, third_party = usage.groups
        self.assertEqual(gemini.name, "Gemini Models")
        self.assertEqual(third_party.name, "Claude and GPT Models")
        self.assertEqual(gemini.weekly().remaining_percent_rounded(), 13)
        self.assertEqual(gemini.weekly().remaining_percent(), 13.26)
        self.assertEqual(gemini.five_hour().remaining_percent_rounded(), 100)
        self.assertEqual(third_party.weekly().remaining_percent_rounded(), 0)
        self.assertTrue(third_party.five_hour().disabled)
        self.assertEqual(third_party.five_hour().reset_in(NOW, "en"), "4h 55m")

    def test_format_matches_panel_language(self) -> None:
        usage = parse_quota_summary(SUMMARY, account="mi***@gmail.com", captured_at="2026-11-30 09:47:46 UTC")
        text = format_antigravity_usage(usage, now=NOW)
        self.assertIn("Gemini Models：13% left / resets in 3d 1h", text)
        self.assertIn("5h limit 100% left / resets in 4h 55m", text)
        self.assertIn("Claude and GPT Models：0% left / resets in 3d 2h", text)
        self.assertIn("剩余 13%（13.26%）", text)
        self.assertIn("已用 87%", text)
        self.assertIn("disabled（当前不适用）", text)
        self.assertIn("零模型对话", text)
        self.assertNotIn("ya29.", text)
        self.assertNotIn("1//", text)

    def test_empty_groups_raise(self) -> None:
        with self.assertRaises(AntigravityUsageError):
            parse_quota_summary({"groups": []})


class CredentialParseTest(unittest.TestCase):
    def test_tokens_are_parsed_but_never_reprd(self) -> None:
        blob = json.dumps(
            {
                "auth_method": "consumer",
                "id_token_email": "user@example.com",
                "token": {
                    "access_token": "ya29.FAKE_ACCESS_TOKEN",
                    "refresh_token": "1//FAKE_REFRESH_TOKEN",
                    "expiry": "2026-11-29T09:45:18.5099805-08:00",
                    "expires_in": 3599,
                    "token_type": "Bearer",
                },
            }
        ).encode("utf-8")
        cred = parse_credential_blob(blob)
        self.assertEqual(cred.access_token, "ya29.FAKE_ACCESS_TOKEN")
        self.assertEqual(cred.refresh_token, "1//FAKE_REFRESH_TOKEN")
        self.assertEqual(cred.email, "user@example.com")
        self.assertEqual(cred.expiry.year, 2026)
        self.assertNotIn("ya29.", repr(cred))
        self.assertNotIn("1//", repr(cred))
        safe = cred.to_safe_dict()
        self.assertNotIn("access_token", safe)
        self.assertNotIn("refresh_token", safe)
        self.assertTrue(safe["has_access_token"])
        self.assertTrue(safe["has_refresh_token"])

    def test_redact_secrets(self) -> None:
        text = "a ya29.ABC.def b 1//XYZ c GOCSPX-SECRET d"
        redacted = redact_secrets(text)
        self.assertNotIn("ya29.", redacted)
        self.assertNotIn("1//", redacted)
        self.assertNotIn("GOCSPX-", redacted)
        self.assertIn("[REDACTED]", redacted)


class FallbackParserTest(unittest.TestCase):
    def test_parse_user_quota_groups_by_provider(self) -> None:
        payload = {
            "buckets": [
                {"modelId": "gemini-3-flash", "remainingFraction": 0.5, "resetTime": "2026-12-03T11:18:41Z"},
                {"modelId": "gemini-3.8-flash-high", "remainingFraction": 0.4, "resetTime": "2026-12-03T11:18:41Z"},
                {"modelId": "claude-sonnet-4-6", "remainingFraction": 0, "resetTime": "2026-12-03T12:22:13Z"},
                {"modelId": "tab_flash_lite_preview", "remainingFraction": 1},
            ]
        }
        usage = parse_user_quota(payload)
        self.assertEqual([g.name for g in usage.groups], ["Gemini Models", "Claude and GPT Models"])
        self.assertEqual(usage.groups[0].weekly().remaining_percent_rounded(), 40)
        self.assertEqual(usage.groups[1].weekly().remaining_percent_rounded(), 0)
        self.assertTrue(any("5h 桶不可用" in n for n in usage.notes))

    def test_parse_available_models_missing_fraction_is_zero(self) -> None:
        payload = {
            "models": {
                "gemini-3.8-flash": {
                    "displayName": "Gemini 3.8 Flash",
                    "modelProvider": "MODEL_PROVIDER_GOOGLE",
                    "quotaInfo": {"remainingFraction": 0.25, "resetTime": "2026-12-03T11:18:41Z"},
                },
                "claude-sonnet-4-6": {
                    "displayName": "Claude Sonnet 4.6",
                    "modelProvider": "MODEL_PROVIDER_ANTHROPIC",
                    "quotaInfo": {"resetTime": "2026-12-03T12:22:13Z"},
                },
            }
        }
        usage = parse_available_models(payload)
        gemini, third = usage.groups
        self.assertEqual(gemini.weekly().remaining_percent_rounded(), 25)
        self.assertEqual(third.weekly().remaining_percent_rounded(), 0)
        self.assertTrue(any("按 0% 处理" in n for n in usage.notes))


if __name__ == "__main__":
    unittest.main()
