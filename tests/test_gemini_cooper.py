"""Offline tests for GeminiCooperAdapter (no network, no Chrome)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness import Blackboard  # noqa: E402
from harness.adapters.gemini_cooper import GeminiCooperAdapter  # noqa: E402
from harness.protocol import JobState  # noqa: E402


class _FakeCooper:
    def __init__(self, answer: str = "```python\nprint('ok')\n```") -> None:
        self.answer = answer
        self.calls: list[dict] = []
        self.TEMPLATE = Path(__file__)

    def ask(self, question, attach_path, conv, timeout, task_mode=False):
        self.calls.append(
            {
                "question": question,
                "attach": attach_path,
                "conv": conv,
                "timeout": timeout,
                "task_mode": task_mode,
            }
        )
        return {
            "answer": self.answer,
            "conv": "c_fake1234",
            "mode": "page+conv" if conv else "page+task",
            "attempts": 1,
            "frames": 3,
            "bytes": 99,
            "elapsed": 1.2,
            "task_fields": {"50": 40, "84": 1},
            "task_mode_captured": True,
        }


async def _drain(adapter: GeminiCooperAdapter, job_id: str, timeout: float = 5.0) -> JobState:
    for _ in range(100):
        status = await adapter.poll(job_id)
        if status.status in (JobState.DONE, JobState.FAILED, JobState.NEEDS_HUMAN):
            return status.status
        await asyncio.sleep(0.02 * timeout / 2)
    raise AssertionError("job did not finish")


class GeminiCooperAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cooper_adapter_"))
        self.bb = Blackboard(self.tmp / "ws", "run_test")
        self.ref = self.bb.write_text_artifact(
            key="design_md",
            filename="design.md",
            content="DESIGN: use exponential backoff and only retry TimeoutError.",
            producer="test",
        )
        self.manifest = self.bb.build_node_input_manifest(
            node_id="node_g2",
            prompt="write the implementation",
            dependency_keys=["design_md"],
            extra={"task_type": "implementation"},
        )
        self.adapter = GeminiCooperAdapter(
            cooper_py=Path(__file__),  # path is only used by the real import
            output_dir=self.tmp / "out",
            conv_id="b826c816fe22c80d",
            timeout_sec=30,
        )
        self.fake = _FakeCooper()
        self.adapter._cooper = self.fake
        self.adapter._cdp_alive = lambda: True  # type: ignore[method-assign]

    def test_health_check_ok(self) -> None:
        health = asyncio.run(self.adapter.health_check())
        self.assertTrue(health.healthy, health.reason)
        self.assertIn("conv=", health.reason)

    def test_submit_poll_fetch_real_contract(self) -> None:
        async def scenario():
            job_id = await self.adapter.submit(
                "implementation", self.manifest, {"conv_id": "b826c816fe22c80d"}
            )
            state = await _drain(self.adapter, job_id)
            self.assertEqual(state, JobState.DONE)
            out = await self.adapter.fetch(job_id)
            return job_id, out

        job_id, out = asyncio.run(scenario())
        text = out.read_text(encoding="utf-8")
        self.assertIn("print('ok')", text)
        self.assertIn("c_fake1234", text)
        self.assertIn("prompt_sha256", text)

        # Pass-by-reference was honored: the artifact body reached the prompt.
        question = self.fake.calls[0]["question"]
        self.assertIn("write the implementation", question)
        self.assertIn("DESIGN: use exponential backoff", question)
        self.assertEqual(self.fake.calls[0]["conv"], "b826c816fe22c80d")

        raw = json.loads((self.adapter.output_dir / f"{job_id}.json").read_text(encoding="utf-8"))
        self.assertEqual(raw["conv"], "c_fake1234")
        self.assertGreater(raw["answer_chars"], 0)
        self.assertTrue(raw["metadata"]["task_mode"])
        self.assertEqual(raw["metadata"]["task_fields"], {"50": 40, "84": 1})
        raw_bytes = Path(raw["raw_answer_path"]).read_bytes()
        self.assertEqual(raw_bytes, self.fake.answer.encode("utf-8"))
        self.assertEqual(
            hashlib.sha256(raw_bytes).hexdigest(),
            raw["metadata"]["raw_answer_sha256"],
        )
        # The human-readable artifact has the header; the raw file must not.
        self.assertNotIn(b"# Gemini (cooper.py) Output", raw_bytes)

    def test_artifact_truncation(self) -> None:
        self.bb.write_text_artifact(
            key="big_md", filename="big.md", content="X" * 5000, producer="test"
        )
        manifest = self.bb.build_node_input_manifest(
            node_id="node_big",
            prompt="summarize",
            dependency_keys=["big_md"],
        )
        self.adapter.max_artifact_chars = 100
        asyncio.run(
            self._run_one(manifest)
        )
        question = self.fake.calls[-1]["question"]
        self.assertIn("truncated at 100 chars", question)
        self.assertLess(len(question), 2000)

    async def _run_one(self, manifest: Path) -> None:
        job_id = await self.adapter.submit("summarize", manifest, {})
        state = await _drain(self.adapter, job_id)
        self.assertEqual(state, JobState.DONE)

    def test_auth_failure_becomes_needs_human(self) -> None:
        def boom(question, attach_path, conv, timeout, task_mode=False):
            err = RuntimeError("HTTP 403: cookie expired")
            err.status = 403  # type: ignore[attr-defined]
            raise err

        self.adapter._cooper = SimpleNamespace(TEMPLATE=Path(__file__), ask=boom)

        async def scenario():
            job_id = await self.adapter.submit("x", self.manifest, {})
            for _ in range(100):
                status = await self.adapter.poll(job_id)
                if status.status is not JobState.RUNNING:
                    return status
                await asyncio.sleep(0.01)
            raise AssertionError("job did not finish")

        status = asyncio.run(scenario())
        self.assertEqual(status.status, JobState.NEEDS_HUMAN)
        self.assertIn("remediation", status.metadata)


class _FakePureCooper(_FakeCooper):
    """Fake for the no-page continuation path (field 1.8.5.1.72 injection)."""

    def __init__(self, answer: str = "# design-recall: backoff\n```python\nprint('ok')\n```",
                 return_conv: str | None = "c_fake1234") -> None:
        super().__init__(answer)
        self.pure_calls: list[dict] = []
        self.return_conv = return_conv

    def _ask_once(self, question, attach=None, conv=None, timeout=30):
        self.pure_calls.append(
            {"question": question, "attach": attach, "conv": conv, "timeout": timeout}
        )
        return {
            "answer": self.answer,
            "conv": self.return_conv if conv is None else self.return_conv,
            "attempts": 1,
            "frames": 9,
            "bytes": 1200,
        }


class GeminiCooperPureConvTest(unittest.TestCase):
    """Node 2 must continue node 1's pure conv without silently losing context."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="cooper_pure_"))
        self.bb = Blackboard(self.tmp / "ws", "run_pure")
        self.ref = self.bb.write_text_artifact(
            key="design_md",
            filename="design.md",
            content="DESIGN: exponential backoff, retry TimeoutError only.",
            producer="test",
        )
        self.manifest = self.bb.build_node_input_manifest(
            node_id="node_g2",
            prompt="write the implementation",
            dependency_keys=["design_md"],
            extra={"task_type": "implementation"},
        )
        self.adapter = GeminiCooperAdapter(
            cooper_py=Path(__file__),
            output_dir=self.tmp / "out",
            conv_id="c_1cc2ae3e446cc471",
            timeout_sec=30,
            conv_mode="pure",
            task_mode=False,
        )
        self.adapter._cdp_alive = lambda: True  # type: ignore[method-assign]

    async def _run_and_read(self, params: dict) -> tuple[dict, str]:
        job_id = await self.adapter.submit("implementation", self.manifest, params)
        for _ in range(200):
            status = await self.adapter.poll(job_id)
            if status.status is not JobState.RUNNING:
                self.assertEqual(status.status, JobState.DONE, status.message)
                break
            await asyncio.sleep(0.01)
        raw = json.loads((self.adapter.output_dir / f"{job_id}.json").read_text(encoding="utf-8"))
        text = (self.adapter.output_dir / f"{job_id}.md").read_text(encoding="utf-8")
        return raw, text

    def test_pure_conv_reuses_same_conv_without_inlining(self) -> None:
        fake = _FakePureCooper(return_conv="c_1cc2ae3e446cc471")
        self.adapter._cooper = fake
        raw, text = asyncio.run(
            self._run_and_read({"conv_from_dependency": True})
        )
        self.assertEqual(len(fake.pure_calls), 1)
        self.assertEqual(fake.pure_calls[0]["conv"], "c_1cc2ae3e446cc471")
        self.assertEqual(fake.calls, [])  # page path must not be used
        self.assertIn("已在本会话上文提供", fake.pure_calls[0]["question"])
        self.assertNotIn("DESIGN: exponential backoff", fake.pure_calls[0]["question"])
        self.assertEqual(raw["conv"], "c_1cc2ae3e446cc471")
        self.assertTrue(raw["metadata"]["conv_reused"])
        self.assertFalse(raw["metadata"]["inline_fallback"])
        self.assertGreater(raw["metadata"]["artifact_chars_saved"], 0)
        self.assertIn("mode: `pure+conv`", text)

    def test_conv_mismatch_falls_back_to_inline_and_is_recorded(self) -> None:
        fake = _FakePureCooper(return_conv="c_different000000")
        self.adapter._cooper = fake
        raw, text = asyncio.run(
            self._run_and_read({"conv_from_dependency": True})
        )
        # first call targeted the conv, second call (fallback) is a new turn
        self.assertEqual(len(fake.pure_calls), 2)
        self.assertEqual(fake.pure_calls[0]["conv"], "c_1cc2ae3e446cc471")
        self.assertIsNone(fake.pure_calls[1]["conv"])
        self.assertIn("DESIGN: exponential backoff", fake.pure_calls[1]["question"])
        self.assertTrue(raw["metadata"]["inline_fallback"])
        self.assertIn("different conv", raw["metadata"]["fallback_reason"])
        self.assertIn("mode: `pure+inline-fallback`", text)
        self.assertIn("inline_fallback:", text)


if __name__ == "__main__":
    unittest.main()
