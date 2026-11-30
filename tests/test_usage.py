"""Usage parsing tests: real page text -> structured quota, no browser needed."""

from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.usage import (  # noqa: E402
    UsageError,
    extract_percent,
    extract_reset,
    format_gemini_usage,
    format_notebooklm_usage,
    parse_gemini_usage,
    parse_notebooklm_usage,
)

GEMINI_BODY = """用量限额
PRO

方案的用量限额决定你在一段时间内可享受的 Gemini 用量。高级模型和功能可能会消耗更多额度。了解详情

刚刚更新

当前用量
info
已使用 25%
重置时间：9:23
每周限额
重置时间：12月2日7:23
已使用 24%
使用 AI Ultra，用量限额是原来的 5 倍
US$99.99/月
升级
用量设置
额外用量
Off
"""

NLM_DIALOG = """Gemini Notebook AI 用量和限额
close

方案的用量限额决定您在一段时间内可享受的 Gemini Notebook 用量。这仅代表您对 Gemini Notebook 的使用情况，不代表其他产品。高级模型和功能可能会消耗更多用量。 了解详情

当前 Gemini Notebook AI 用量
已使用 0%
重置时间：9:34
每周限额
已使用 0%
重置时间：12月4日7:34
升级到 AI Ultra：获享更高用量限额，足有 AI Pro 方案的 5 倍
升级
"""


class GeminiUsageParseTest(unittest.TestCase):
    def test_parse_real_page_body(self) -> None:
        usage = parse_gemini_usage(GEMINI_BODY, url="https://gemini.google.com/usage")
        self.assertEqual(usage.plan, "PRO")
        self.assertEqual(usage.updated, "刚刚更新")
        self.assertEqual(len(usage.periods), 2)
        current, weekly = usage.periods
        self.assertEqual(current.label, "当前用量")
        self.assertEqual(current.used_percent, 25.0)
        self.assertEqual(current.reset, "9:23")
        self.assertEqual(current.window, "5 小时窗口")
        self.assertEqual(weekly.label, "每周限额")
        self.assertEqual(weekly.used_percent, 24.0)
        self.assertEqual(weekly.reset, "12月2日7:23")
        self.assertTrue(any("absolute" in n or "绝对上限" in n for n in usage.notes))

    def test_precise_card_text_wins_over_body(self) -> None:
        usage = parse_gemini_usage(
            GEMINI_BODY,
            current_text="当前用量 已使用 26% 重置时间：9:23",
            weekly_text="每周限额 已使用 24% 重置时间：12月2日7:23",
        )
        self.assertEqual(usage.periods[0].used_percent, 26.0)

    def test_english_page(self) -> None:
        body = (
            "Usage limits\nPRO\n\nYour plan's limits...\n\nCurrent usage\n25% used\n"
            "Resets at: 9:23\nWeekly limit\nResets on: Dec 2 7:23\n24% used\n"
        )
        usage = parse_gemini_usage(body)
        self.assertEqual(usage.plan, "PRO")
        self.assertEqual(usage.periods[0].used_percent, 25.0)
        self.assertEqual(usage.periods[1].used_percent, 24.0)

    def test_percent_and_reset_helpers(self) -> None:
        self.assertEqual(extract_percent("已使用 25%"), 25.0)
        self.assertEqual(extract_percent("已使用 7.5％"), 7.5)
        self.assertEqual(extract_percent("no numbers here"), None)
        self.assertEqual(extract_reset("重置时间：12月2日7:23"), "12月2日7:23")
        self.assertEqual(extract_reset("Resets at: 9:23"), "9:23")

    def test_relative_update_time(self) -> None:
        usage = parse_gemini_usage(
            "用量限额\nPRO\n23 分钟前更新\n已使用 5%\n重置时间：9:00"
        )
        self.assertEqual(usage.updated, "23 分钟前更新")
        self.assertEqual(usage.periods[0].used_percent, 5.0)

    def test_missing_percent_raises(self) -> None:
        with self.assertRaises(UsageError):
            parse_gemini_usage("用量限额\nPRO\n页面加载失败")

    def test_format_contains_required_fields(self) -> None:
        text = format_gemini_usage(parse_gemini_usage(GEMINI_BODY))
        self.assertIn("在线 Gemini 模型用量：PRO", text)
        self.assertIn("已使用 25%", text)
        self.assertIn("重置时间：9:23", text)
        self.assertIn("已使用 24%", text)
        self.assertIn("页面只显示百分比", text)


class NotebookLMUsageParseTest(unittest.TestCase):
    def test_parse_dialog(self) -> None:
        usage = parse_notebooklm_usage(NLM_DIALOG, url="https://notebook.google.com/")
        self.assertIn("Gemini Notebook AI 用量和限额", usage.title)
        self.assertEqual(len(usage.periods), 2)
        current, weekly = usage.periods
        self.assertEqual(current.used_percent, 0.0)
        self.assertEqual(current.reset, "9:34")
        self.assertEqual(weekly.used_percent, 0.0)
        self.assertEqual(weekly.reset, "12月4日7:34")

    def test_missing_percent_raises(self) -> None:
        with self.assertRaises(UsageError):
            parse_notebooklm_usage("Gemini Notebook AI 用量和限额\n加载中")

    def test_format(self) -> None:
        text = format_notebooklm_usage(parse_notebooklm_usage(NLM_DIALOG))
        self.assertIn("NotebookLM 用量", text)
        self.assertIn("已使用 0%", text)
        self.assertIn("重置时间：9:34", text)


@unittest.skipUnless(
    os.environ.get("HARNESS_CDP_LIVE") == "1",
    "set HARNESS_CDP_LIVE=1 to hit the live Chrome CDP endpoint",
)
class LiveUsageTest(unittest.TestCase):
    def test_live_gemini_and_notebooklm(self) -> None:
        from harness.usage import collect_usage

        report = collect_usage(include_notebooklm=True, timeout=30.0)
        self.assertIsNotNone(report["gemini"], report.get("gemini_error"))
        self.assertIsNone(report["gemini_error"])
        self.assertIsNotNone(report["notebooklm"], report.get("notebooklm_error"))


if __name__ == "__main__":
    unittest.main()
