"""Topology tests for the unified orchestrator (no network, no repo writes)."""

from __future__ import annotations

import io
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness.adapters import MockToolAdapter  # noqa: E402
from harness.blackboard import Blackboard  # noqa: E402
from harness.orchestrator import (  # noqa: E402
    GeminiRawOutput,
    UnifiedOrchestrator,
    _print_gemini_raw_blocks,
)
from harness.router import OfflineTask, OnlineTask, RoutePlan, Router  # noqa: E402


class OrchestratorTopologyTest(unittest.TestCase):
    def test_online_parallel_offline_serial_summary_waits_all(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workdir = Path(tmp).resolve()
            blackboard = Blackboard(workspace_dir=workdir / "ws", run_id="topology")
            adapters = {
                "gemini_web": MockToolAdapter("gemini_web", workdir / "g"),
                "antigravity": MockToolAdapter("antigravity", workdir / "a"),
            }
            orch = UnifiedOrchestrator(
                adapters=adapters,
                blackboard=blackboard,
                workdir=workdir,
                router=Router(default_cwd=workdir),
            )
            plan = RoutePlan(
                request="r",
                rationale="s",
                online=[
                    OnlineTask(id="o1", kind="gemini", instruction="a"),
                    OnlineTask(id="o2", kind="gemini", instruction="b"),
                ],
                offline=[
                    OfflineTask(id="f1", instruction="c", cwd=str(workdir), acceptance="d"),
                    OfflineTask(id="f2", instruction="e", cwd=str(workdir), acceptance="f"),
                ],
            )
            nodes = {n.node_id: n for n in orch._build_exec_nodes(plan)}
            self.assertEqual(nodes["online_o1"].depends_on, [])
            self.assertEqual(nodes["online_o2"].depends_on, [])
            self.assertEqual(nodes["offline_f1"].depends_on, [])
            self.assertEqual(nodes["offline_f2"].depends_on, ["offline_f1"])
            self.assertEqual(
                set(nodes["final_summary"].depends_on),
                {"online_o1", "online_o2", "offline_f1", "offline_f2"},
            )


class GeminiRawBlockTest(unittest.TestCase):
    def test_blocks_are_printed_verbatim_with_annotation(self) -> None:
        blocks = [
            GeminiRawOutput(
                node_id="online_o1",
                path="C:/run/raw.md",
                text="第一行\n第二行（原文，不改写）",
                sha256="0" * 64,
            )
        ]
        out = io.StringIO()
        with redirect_stdout(out):
            _print_gemini_raw_blocks(blocks)
        text = out.getvalue()
        self.assertIn("=== 调用 Gemini ===", text)
        self.assertIn("第一行\n第二行（原文，不改写）", text)
        self.assertIn("=== ", text)
        self.assertIn("online_o1", text)
        self.assertIn("C:/run/raw.md", text)


if __name__ == "__main__":
    unittest.main()
