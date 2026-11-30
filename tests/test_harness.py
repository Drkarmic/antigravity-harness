"""Automated unit & integration tests for Normalized Multi-Tool Harness."""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from colab_worker.worker import process_one_job  # noqa: E402
from harness import (  # noqa: E402
    Blackboard,
    CircuitBreakerPolicy,
    DAGNode,
    DAGScheduler,
)
from harness.adapters import (  # noqa: E402
    AntigravityCLIAdapter,
    ColabDriveQueueAdapter,
    MockToolAdapter,
)
from harness.adapters.notebooklm_mcp import _format_research_markdown  # noqa: E402


class HarnessTestSuite(unittest.IsolatedAsyncioTestCase):
    async def test_dag_parallel_execution_and_pass_by_reference(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            bb = Blackboard(ws, "run_parallel")
            staging = ws / "staging"
            adapters = {
                "notebooklm_mcp": MockToolAdapter("notebooklm_mcp", staging, simulated_delay_sec=0.15),
                "colab_drive": MockToolAdapter("colab_drive", staging, simulated_delay_sec=0.15),
                "gemini_web": MockToolAdapter("gemini_web", staging, simulated_delay_sec=0.05),
                "antigravity": MockToolAdapter("antigravity", staging, simulated_delay_sec=0.05),
            }
            nodes = [
                DAGNode("A", "notebooklm_mcp", "research", "Research topic", "research_md", poll_interval_sec=0.02),
                DAGNode("D", "colab_drive", "benchmark", "Run GPU bench", "metrics_json", poll_interval_sec=0.02),
                DAGNode("B", "gemini_web", "plan", "Draft plan", "plan_md", depends_on=["A"], poll_interval_sec=0.02),
                DAGNode("C", "antigravity", "code", "Apply edits", "report_md", depends_on=["B", "D"], poll_interval_sec=0.02),
            ]
            scheduler = DAGScheduler(adapters=adapters, blackboard=bb)
            res = await scheduler.run(nodes)
            self.assertEqual(res.status, "completed")
            for key in ("research_md", "metrics_json", "plan_md", "antigravity_report_md")[:3]:
                self.assertTrue(bb.has(key))
            self.assertTrue(bb.has("report_md"))
            # Verify pass-by-reference manifest for node C contained both B and D paths
            c_manifest = json.loads((bb.inputs_dir / "C_input.json").read_text(encoding="utf-8"))
            self.assertIn("plan_md", c_manifest["input_artifacts"])
            self.assertIn("metrics_json", c_manifest["input_artifacts"])

    async def test_circuit_breaker_pause_and_resume_on_needs_human(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            bb = Blackboard(ws, "run_breaker")
            staging = ws / "staging"
            gemini = MockToolAdapter("gemini_web", staging, simulated_delay_sec=0.02, trigger_needs_human_once=True)
            adapters = {
                "notebooklm_mcp": MockToolAdapter("notebooklm_mcp", staging, simulated_delay_sec=0.02),
                "gemini_web": gemini,
            }
            nodes = [
                DAGNode("A", "notebooklm_mcp", "research", "Fetch", "research_md", poll_interval_sec=0.01),
                DAGNode("B", "gemini_web", "plan", "Plan", "plan_md", depends_on=["A"], poll_interval_sec=0.01),
            ]
            scheduler = DAGScheduler(adapters=adapters, blackboard=bb)
            first_run = await scheduler.run(nodes)
            self.assertEqual(first_run.status, "paused")
            self.assertEqual(first_run.records["A"].status, "done")
            self.assertEqual(first_run.records["B"].status, "paused_human")

            # Resume should NOT re-run A (attempts stays 1) and should complete B
            resumed = await scheduler.run(nodes, resume=True)
            self.assertEqual(resumed.status, "completed")
            self.assertEqual(resumed.records["A"].attempts, 1)
            self.assertEqual(resumed.records["B"].status, "done")

    async def test_circuit_breaker_on_consecutive_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp)
            bb = Blackboard(ws, "run_fail")
            adapters = {
                "antigravity": MockToolAdapter("antigravity", ws / "staging", simulated_delay_sec=0.01, fail_times=5),
            }
            nodes = [DAGNode("C", "antigravity", "code", "Fix bug", "report_md", poll_interval_sec=0.01)]
            scheduler = DAGScheduler(
                adapters=adapters,
                blackboard=bb,
                breaker=CircuitBreakerPolicy(max_consecutive_failures=2, retry_backoff_sec=0.01),
            )
            res = await scheduler.run(nodes)
            self.assertEqual(res.status, "paused")
            self.assertEqual(res.records["C"].attempts, 3)  # 1 initial + 2 retries -> trip breaker

    async def test_colab_drive_queue_and_worker_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue_dir = root / "drive_jobs"
            local_out = root / "local_out"
            adapter = ColabDriveQueueAdapter(drive_queue_dir=queue_dir, local_output_dir=local_out)
            health = await adapter.health_check()
            self.assertTrue(health.healthy)

            input_file = root / "in.json"
            input_file.write_text(json.dumps({"instruction": "run smoke test"}), encoding="utf-8")
            job_id = await adapter.submit("benchmark", input_file, {"accelerator": "T4"})

            pending_files = list((queue_dir / "pending").glob("*.json"))
            self.assertEqual(len(pending_files), 1)
            process_one_job(queue_dir, pending_files[0])

            status = await adapter.poll(job_id)
            self.assertEqual(status.status.value, "done")
            artifact = await adapter.fetch(job_id)
            self.assertTrue(artifact.exists())
            data = json.loads(artifact.read_text(encoding="utf-8"))
            self.assertEqual(data["job_id"], job_id)

    async def test_antigravity_cli_adapter_with_python_stub(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Use python3 -c as a deterministic stand-in for `agy` binary
            adapter = AntigravityCLIAdapter(
                repo_dir=root,
                output_dir=root / "out",
                cli_binary=sys.executable,
                extra_args=["-c", "import sys; print('AGY_OK:', sys.argv[1][:40])"],
                capture_git_diff=False,
            )
            in_manifest = root / "manifest.json"
            in_manifest.write_text(json.dumps({"instruction": "test"}), encoding="utf-8")
            job_id = await adapter.submit("code_and_test", in_manifest)
            for _ in range(50):
                st = await adapter.poll(job_id)
                if st.status.value == "done":
                    break
                await asyncio.sleep(0.02)
            self.assertEqual(st.status.value, "done")
            report = await adapter.fetch(job_id)
            self.assertIn("AGY_OK:", report.read_text(encoding="utf-8"))

    async def test_notebooklm_payload_is_unwrapped_to_markdown(self) -> None:
        raw = json.dumps(
            {
                "answer": "## 结论\n\n指数退避要点 [1]。",
                "references": [
                    {"source_id": "src-a", "citation_number": 1},
                    {"source_id": "src-a", "citation_number": 2},
                    {"source_id": "src-b", "citation_number": 3, "title": "Python 文档"},
                ],
            },
            ensure_ascii=False,
        )
        md = _format_research_markdown(raw, "nlm_test", "ask_notebook", "nb-1")
        self.assertNotIn('{"answer"', md)
        self.assertIn("## 结论", md)
        self.assertIn("指数退避要点 [1]。", md)
        self.assertIn("## 参考来源", md)
        self.assertIn("共 3 条引用，2 个来源", md)
        self.assertIn("1. 来源 `src-a` — 引用 #1–#2", md)
        self.assertIn("2. Python 文档 — 引用 #3", md)

    async def test_notebooklm_plain_text_and_empty_answer(self) -> None:
        plain = _format_research_markdown("纯文本研究结论", "nlm_plain", "ask_notebook", "nb-2")
        self.assertIn("纯文本研究结论", plain)
        self.assertNotIn("## 参考来源", plain)
        empty = _format_research_markdown(
            json.dumps({"answer": "", "references": []}), "nlm_empty", "ask_notebook", "nb-3"
        )
        self.assertIn("（NotebookLM 返回空答案。）", empty)
        self.assertNotIn('{"answer"', empty)

    async def test_cycle_detection_rejects_invalid_dag(self) -> None:
        nodes = [
            DAGNode("A", "mock", "t", "p", "a", depends_on=["B"]),
            DAGNode("B", "mock", "t", "p", "b", depends_on=["A"]),
        ]
        with self.assertRaises(ValueError):
            DAGScheduler.validate_dag(nodes)


if __name__ == "__main__":
    unittest.main()
