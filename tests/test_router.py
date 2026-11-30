"""Router parsing tests: the JSON must survive messy Gemini formatting."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.router import RoutePlanParseError, Router, parse_route_plan  # noqa: E402


class RouterPromptPolicyTest(unittest.TestCase):
    def test_prompt_makes_online_the_default_with_local_effect_exceptions(self) -> None:
        router = Router(default_cwd=ROOT / "harness_workspace")
        prompt = router.build_prompt("给我一份测试方案，不要改文件")
        self.assertIn("网页端 Gemini 优先", prompt)
        self.assertIn("默认把全部工作保留在 online", prompt)
        self.assertIn("部署到本地", prompt)
        self.assertIn("修改/创建/删除本地文件", prompt)
        self.assertIn("在本地运行测试", prompt)
        self.assertIn("在本地执行命令", prompt)
        self.assertIn("正例", prompt)
        self.assertIn("反例", prompt)
        self.assertIn("why_offline", prompt)
        self.assertIn('"offline": []', prompt)


class RoutePlanParseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.cwd = (ROOT / "harness_workspace").resolve()

    def parse(self, raw: str):
        return parse_route_plan(raw, request="test", default_cwd=self.cwd, allowed_root=self.cwd)

    def test_clean_json(self) -> None:
        plan = self.parse(
            '{"summary":"s","online":[{"id":"o1","kind":"gemini","instruction":"解释"}],'
            '"offline":[]}'
        )
        self.assertEqual(plan.rationale, "s")
        self.assertEqual(len(plan.online), 1)
        self.assertEqual(plan.offline, [])

    def test_prose_fence_trailing_comma(self) -> None:
        raw = """好的，分析如下。

```json
{
  "summary": "写文件必须线下",
  "online": [{"id": "o1", "kind": "gemini", "instruction": "给要点"}],
  "offline": [{"id": "f1", "instruction": "创建 hello.py", "cwd": ".", "acceptance": "存在",}],
}
```
以上。
"""
        plan = self.parse(raw)
        self.assertEqual(len(plan.offline), 1)
        self.assertEqual(plan.offline[0].cwd, str(self.cwd))
        self.assertTrue(any("fenced_block" in d or "prose_object" in d or "修复" in d for d in plan.diagnostics))

    def test_python_style_dict(self) -> None:
        raw = """{'summary': 's', 'online': [], 'offline': [
            {'id': 'f1', 'instruction': 'run pytest', 'cwd': '.', 'acceptance': 'exit 0'}
        ]}"""
        plan = self.parse(raw)
        self.assertEqual(plan.offline[0].instruction, "run pytest")
        self.assertEqual(plan.offline[0].acceptance, "exit 0")

    def test_bare_string_offline_gets_defaults(self) -> None:
        plan = self.parse('{"online": ["只解释"], "offline": ["运行测试"]}')
        self.assertEqual(plan.online[0].kind, "gemini")
        self.assertEqual(plan.offline[0].cwd, str(self.cwd))
        self.assertIn("退出码", plan.offline[0].acceptance)
        self.assertTrue(any("字符串" in d for d in plan.diagnostics))

    def test_nested_plan_key_and_duplicate_ids(self) -> None:
        raw = """{"plan": {"summary": "s", "online": [
            {"id": "x", "kind": "nlm", "instruction": "查资料"},
            {"id": "x", "kind": "gemini", "instruction": "解释"}
        ], "offline": []}}"""
        plan = self.parse(raw)
        self.assertEqual(plan.online[0].kind, "notebooklm")
        self.assertEqual([t.id for t in plan.online], ["x", "x_2"])

    def test_offline_why_is_kept_for_policy_audit(self) -> None:
        plan = self.parse(
            '{"online": [], "offline": [{"id": "f1", "instruction": "run pytest", '
            '"cwd": ".", "acceptance": "exit 0", "why_offline": "类别 3：本地跑测试"}]}'
        )
        self.assertEqual(plan.offline[0].why_offline, "类别 3：本地跑测试")

    def test_cwd_escape_rejected(self) -> None:
        raw = '{"online": [], "offline": [{"instruction": "x", "cwd": "..", "acceptance": "y"}]}'
        with self.assertRaises(RoutePlanParseError):
            self.parse(raw)

    def test_no_json_reports_attempts(self) -> None:
        with self.assertRaises(RoutePlanParseError) as ctx:
            self.parse("我拒绝输出 JSON。")
        self.assertIn("whole_answer", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
