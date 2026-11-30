"""Offline tests for the rewritten Deep Research CDP flow (no Chrome).

Locks in the two bugs found during the live run:
1. plan generation also shows "停止回答" -> must not be treated as research started;
2. the plan body must never be accepted as a finished report.
"""
from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.adapters import gemini_cdp  # noqa: E402
from harness.adapters.gemini_cdp import (  # noqa: E402
    DeepResearchCDPAdapter,
    _DR_CLICK_START_JS,
    _DR_ENTER_JS,
    _DR_EXTRACT_JS,
    _DR_PLAN_TEXT_JS,
    _DR_STATE_JS,
    _DR_SUBMIT_JS,
)


def _state(**kw):
    base = {
        "composer": True,
        "sign_in": False,
        "captcha": False,
        "has_stop": False,
        "stop_label": "",
        "has_start": False,
        "start_disabled": None,
        "start_label": "",
        "chip_active": True,
        "chip_label": "取消选择“Deep Research”",
        "report_chars": 0,
        "report_title": "",
        "end_marker": False,
        "used_sources": 0,
        "unused_sources": 0,
        "mc_count": 1,
        "last_mc_text": "",
        "body_tail": "",
    }
    base.update(kw)
    return base


class _FakeCDP:
    def __init__(self, states, plan_text="PLAN-TEXT", report=None):
        self.states = list(states)
        self.plan_text = plan_text
        self.report = report
        self.state_calls = 0
        self.clicked = 0
        self.default = self.states[-1] if self.states else _state()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def send(self, method, params=None):
        return {}

    async def eval(self, expression):
        if expression is _DR_STATE_JS:
            self.state_calls += 1
            return self.states.pop(0) if self.states else self.default
        if expression is _DR_ENTER_JS:
            return {"ok": True, "chip": "取消选择“Deep Research”"}
        if expression is _DR_PLAN_TEXT_JS:
            return self.plan_text
        if expression is _DR_CLICK_START_JS:
            self.clicked += 1
            return {"ok": True, "plan": self.plan_text}
        if expression is _DR_EXTRACT_JS:
            return dict(self.report or {})
        if "send_button_not_found" in expression:  # the submitted prompt JS
            return {"ok": True}
        raise AssertionError(f"unexpected JS: {expression[:80]}")


class DeepResearchFlowTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, adapter, manifest, fake, params):
        with patch.object(gemini_cdp, "_CDPSession", lambda ws: fake), \
             patch.object(adapter, "_pick_ws_url", new=AsyncMock(return_value=("ws://fake", None))), \
             patch.object(adapter, "_wait_page_ready", new=AsyncMock(return_value=_state())):
            job_id = await adapter.submit("deep_research", manifest, params)
            for _ in range(200):
                st = await adapter.poll(job_id)
                if st.status.value in ("done", "failed", "needs_human"):
                    return job_id, st
                await asyncio.sleep(0.01)
        raise AssertionError("job did not finish")

    async def test_plan_text_fallback_never_claims_report(self):
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "m.json"
            manifest.write_text(json.dumps({"instruction": "hello", "input_artifacts": {}}),
                                 encoding="utf-8")
            adapter = DeepResearchCDPAdapter(Path(td) / "out", fresh_tab=True)
            fake = _FakeCDP(states=[_state() for _ in range(30)], plan_text="THIS IS THE PLAN")
            job_id, st = await self._run(
                adapter, manifest, fake,
                {"plan_wait_sec": 0.15, "poll_interval_sec": 0.01},
            )
            self.assertEqual(st.status.value, "done")
            self.assertTrue(st.metadata.get("plan_only"))
            text = (Path(td) / "out" / f"{job_id}_output.md").read_text(encoding="utf-8")
            self.assertIn("THIS IS THE PLAN", text)
            self.assertIn("未启动", text)
            self.assertNotIn("报告中使用的来源", text)

    async def test_report_requires_stable_dedicated_body(self):
        report = {
            "ok": True,
            "url": "https://gemini.google.com/app/fake",
            "report_title": "REPORT TITLE",
            "topic": "TOPIC",
            "body_chars": 500,
            "markdown": "# REPORT TITLE\n\n" + ("body " * 100),
            "used_sources": [{"domain": "example.com", "title": "Example", "url": "https://example.com"}],
            "unused_sources": [],
        }
        # plan -> click -> stop -> transition (no body) -> body 500 stable x3
        states = [
            _state(has_start=False, has_stop=False),                     # planning
            _state(has_start=True, start_disabled=False, last_mc_text="PLAN"),  # click
            _state(has_stop=True),                                       # research started
            _state(has_stop=True, report_chars=0),                       # searching
            _state(has_stop=False, report_chars=0),                      # transition lull
            _state(has_stop=False, report_chars=500, end_marker=False),  # body appears
            _state(has_stop=False, report_chars=500, end_marker=True),
            _state(has_stop=False, report_chars=500, end_marker=True),
        ]
        with tempfile.TemporaryDirectory() as td:
            manifest = Path(td) / "m.json"
            manifest.write_text(json.dumps({"instruction": "hello", "input_artifacts": {}}),
                                 encoding="utf-8")
            adapter = DeepResearchCDPAdapter(Path(td) / "out", fresh_tab=True)
            fake = _FakeCDP(states=states, report=report)
            job_id, st = await self._run(
                adapter, manifest, fake,
                {"plan_wait_sec": 5, "poll_interval_sec": 0.01, "stable_polls": 3},
            )
            self.assertEqual(st.status.value, "done")
            self.assertEqual(fake.clicked, 1)
            self.assertEqual(st.metadata["stable_polls"], 3)
            self.assertEqual(st.metadata["report_chars"], 500)
            text = (Path(td) / "out" / f"{job_id}_output.md").read_text(encoding="utf-8")
            self.assertEqual(text.count("# REPORT TITLE"), 1)  # no duplicate H1
            self.assertIn("报告中使用的来源", text)
            self.assertIn("https://example.com", text)


if __name__ == "__main__":
    unittest.main()
