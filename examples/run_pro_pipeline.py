"""Starter 4-Node DAG Pipeline for Google AI Pro Account.

Demonstrates the exact workflow topology:
  - Node A (notebooklm_mcp): Research external docs -> research.md
  - Node D (colab_drive):    In parallel with A/B, run cloud benchmark -> metrics.json
  - Node B (gemini_web):     Depends on A; synthesize plan -> plan.md
  - Node C (antigravity):    Depends on B & D; execute code edits/tests -> report.md

Modes:
  --mode dry-run   : Run immediately with zero external dependencies (MockToolAdapter)
  --mode gemini-real: Two real Gemini nodes through cooper.py (design -> impl)
  --mode full-real: Three real nodes: NotebookLM research -> Gemini design -> Gemini impl
  --mode stage1    : Live Antigravity + NotebookLM MCP, mock Colab/Gemini Web
  --mode stage2    : Live Antigravity + NotebookLM MCP + Colab Drive, mock Gemini Web
  --mode stage3    : All 5 Pro tools live (requires Chrome CDP on port 9222)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness import (  # noqa: E402
    Blackboard,
    CircuitBreakerPolicy,
    DAGNode,
    DAGScheduler,
    ToolAdapter,
)
from harness.orchestrator import resolve_cooper_py  # noqa: E402
from harness.adapters import (  # noqa: E402
    AntigravityCLIAdapter,
    ColabDriveQueueAdapter,
    DeepResearchCDPAdapter,
    GeminiCooperAdapter,
    GeminiWebCDPAdapter,
    MockToolAdapter,
    NotebookLMMCPAdapter,
)


def build_adapters(mode: str, cfg: dict, artifacts_tmp: Path, simulate_breaker: bool) -> dict[str, ToolAdapter]:
    acfg = cfg["adapters"]
    if mode == "dry-run":
        return {
            "notebooklm_mcp": MockToolAdapter("notebooklm_mcp", artifacts_tmp, simulated_delay_sec=0.15),
            "gemini_web": MockToolAdapter(
                "gemini_web",
                artifacts_tmp,
                simulated_delay_sec=0.15,
                trigger_needs_human_once=simulate_breaker,
            ),
            "antigravity": MockToolAdapter("antigravity", artifacts_tmp, simulated_delay_sec=0.15),
            "colab_drive": MockToolAdapter("colab_drive", artifacts_tmp, simulated_delay_sec=0.2),
            "deep_research": MockToolAdapter("deep_research", artifacts_tmp, simulated_delay_sec=0.2),
        }

    if mode == "gemini-real":
        gcfg = acfg["gemini_web"]
        return {
            "gemini_web": GeminiCooperAdapter(
                cooper_py=resolve_cooper_py(cfg),
                output_dir=artifacts_tmp / "gemini_web",
                conv_id=gcfg.get("conv_id", ""),
                timeout_sec=int(gcfg.get("timeout_sec", 240)),
                max_artifact_chars=int(gcfg.get("max_artifact_chars", 12000)),
                cdp_probe_url=gcfg["cdp_url"].rstrip("/") + "/json/version",
                conv_mode=gcfg.get("conv_mode", "pure"),
            )
        }

    if mode == "nlm-real":
        ncfg = acfg["notebooklm_mcp"]
        return {
            "notebooklm_mcp": NotebookLMMCPAdapter(
                server_command=ncfg["server_command"],
                output_dir=artifacts_tmp / "notebooklm",
                cookie_storage_path=Path(ncfg["cookie_storage_path"]),
                default_notebook_id=ncfg.get("default_notebook_id", ""),
                tool_name=ncfg.get("tool_name", "ask_notebook"),
            )
        }

    if mode == "full-real":
        ncfg = acfg["notebooklm_mcp"]
        gcfg = acfg["gemini_web"]
        return {
            "notebooklm_mcp": NotebookLMMCPAdapter(
                server_command=ncfg["server_command"],
                output_dir=artifacts_tmp / "notebooklm",
                cookie_storage_path=Path(ncfg["cookie_storage_path"]),
                default_notebook_id=ncfg.get("default_notebook_id", ""),
                tool_name=ncfg.get("tool_name", "ask_notebook"),
            ),
            "gemini_web": GeminiCooperAdapter(
                cooper_py=resolve_cooper_py(cfg),
                output_dir=artifacts_tmp / "gemini_web",
                conv_id=gcfg.get("conv_id", ""),
                timeout_sec=int(gcfg.get("timeout_sec", 240)),
                max_artifact_chars=int(gcfg.get("max_artifact_chars", 12000)),
                cdp_probe_url=gcfg["cdp_url"].rstrip("/") + "/json/version",
                conv_mode=gcfg.get("conv_mode", "pure"),
            ),
        }

    if mode == "agy-real":
        acfg = cfg["adapters"]["antigravity"]
        return {
            "antigravity": AntigravityCLIAdapter(
                repo_dir=Path(acfg.get("real_repo_dir") or acfg["repo_dir"]),
                output_dir=artifacts_tmp / "antigravity",
                cli_binary=acfg["cli_binary"],
                extra_args=["--print", "--dangerously-skip-permissions"],
            )
        }

    adapters: dict[str, ToolAdapter] = {
        "antigravity": AntigravityCLIAdapter(
            repo_dir=Path(acfg["antigravity"]["repo_dir"]),
            output_dir=artifacts_tmp / "antigravity",
            cli_binary=acfg["antigravity"]["cli_binary"],
            extra_args=acfg["antigravity"].get("extra_args", []),
        ),
        "notebooklm_mcp": NotebookLMMCPAdapter(
            server_command=acfg["notebooklm_mcp"]["server_command"],
            output_dir=artifacts_tmp / "notebooklm",
            cookie_storage_path=Path(acfg["notebooklm_mcp"]["cookie_storage_path"]),
            default_notebook_id=acfg["notebooklm_mcp"].get("default_notebook_id", ""),
            tool_name=acfg["notebooklm_mcp"].get("tool_name", "ask_notebook"),
        ),
    }

    if mode in ("stage2", "stage3"):
        adapters["colab_drive"] = ColabDriveQueueAdapter(
            drive_queue_dir=Path(acfg["colab_drive"]["drive_queue_dir"]),
            local_output_dir=artifacts_tmp / "colab",
            monthly_ccu_budget=int(acfg["colab_drive"].get("pro_monthly_ccu_budget", 200)),
        )
    else:
        adapters["colab_drive"] = MockToolAdapter("colab_drive", artifacts_tmp, simulated_delay_sec=0.15)

    if mode == "stage3":
        adapters["gemini_web"] = GeminiWebCDPAdapter(
            output_dir=artifacts_tmp / "gemini_web",
            cdp_url=acfg["gemini_web"]["cdp_url"],
            target_url_prefix=acfg["gemini_web"]["target_url_prefix"],
        )
        adapters["deep_research"] = DeepResearchCDPAdapter(
            output_dir=artifacts_tmp / "deep_research",
            cdp_url=acfg["deep_research"]["cdp_url"],
            drive_export_dir=Path(acfg["deep_research"]["drive_export_dir"]),
        )
    else:
        adapters["gemini_web"] = MockToolAdapter("gemini_web", artifacts_tmp, simulated_delay_sec=0.15)
        adapters["deep_research"] = MockToolAdapter("deep_research", artifacts_tmp, simulated_delay_sec=0.15)

    return adapters


def build_default_dag(goal: str) -> list[DAGNode]:
    return [
        DAGNode(
            node_id="node_a_research",
            adapter_name="notebooklm_mcp",
            task_type="research",
            prompt=f"围绕以下需求检索资料并输出结构化调研报告：{goal}",
            output_key="research_md",
            depends_on=[],
            poll_interval_sec=0.1,
        ),
        DAGNode(
            node_id="node_d_colab_bench",
            adapter_name="colab_drive",
            task_type="benchmark",
            prompt=f"在 Colab 云端运行基准评估脚本并输出指标 JSON：{goal}",
            output_key="metrics_json",
            depends_on=[],
            poll_interval_sec=0.1,
        ),
        DAGNode(
            node_id="node_b_plan",
            adapter_name="gemini_web",
            task_type="architecture_plan",
            prompt="读取 research_md 并结合代码库结构，输出可执行改造方案 plan.md",
            output_key="plan_md",
            depends_on=["node_a_research"],
            poll_interval_sec=0.1,
        ),
        DAGNode(
            node_id="node_c_antigravity",
            adapter_name="antigravity",
            task_type="code_and_test",
            prompt="读取 plan.md 与 metrics.json，执行代码修改并运行单元测试，输出测试与 diff 报告",
            output_key="antigravity_report_md",
            depends_on=["node_b_plan", "node_d_colab_bench"],
            poll_interval_sec=0.1,
        ),
    ]


def build_gemini_real_dag(
    goal: str, break_conv: bool = False, page_new: bool = False
) -> list[DAGNode]:
    """Two real Gemini nodes: design -> implementation, handed off by blackboard.

    Node 2 continues node 1's Gemini conversation (`conv_from_dependency`) on
    the pure HTTP path, so the design is never re-inlined.  The adapter verifies
    that the returned conv id equals the target; if not, it falls back to a
    fresh pure turn with design_md inlined and records why.  `break_conv=True`
    overrides node 2 with a deliberately invalid conv id to drill the
    NEEDS_HUMAN / --resume path.
    """
    impl_params: dict[str, object] = {"conv_from_dependency": True}
    if break_conv:
        impl_params["conv_id"] = "c_0000000000000000"
        # Keep the real timeout: the bogus-conv turn should fail/return a
        # different conv quickly, and the inline fallback still needs a full
        # turn's worth of time to produce a real answer.
        impl_params["timeout_sec"] = 120
    return [
        DAGNode(
            node_id="node_g1_design",
            adapter_name="gemini_web",
            task_type="design_note",
            prompt=(
                f"总体目标：{goal}。请用不超过 200 字给出一个 Python 函数 "
                "retry_call(fn, attempts=3, base_delay=0.5) 的设计要点"
                "（指数退避、异常分类、日志、返回值）。不要写代码，只给要点。"
            ),
            output_key="design_md",
            depends_on=[],
            params={"page_new": True} if page_new else {},
            poll_interval_sec=1.0,
            timeout_sec=300.0,
        ),
        DAGNode(
            node_id="node_g2_impl",
            adapter_name="gemini_web",
            task_type="implementation",
            prompt=(
                "接上文：先用一行输出 `# design-recall: <不超过 30 字，复述上文设计里"
                "对退避与异常分类的要求>`，这一行用于证明你确实看到了上文设计；"
                "然后再写出完整可运行的 retry_call 实现："
                "Python 3.10+、仅标准库、指数退避、只重试指定异常、带 logging，"
                "并附 __main__ 自测。自测必须能被 `python <文件>` 直接运行通过："
                "禁止在嵌套函数里用 nonlocal 引用 __main__ 块中的变量（会 SyntaxError），"
                "计数器请用 list 或类实例。design-recall 之后只输出一个 ```python "
                "代码块，不要解释。"
            ),
            output_key="impl_md",
            depends_on=["node_g1_design"],
            params=impl_params,
            poll_interval_sec=1.0,
            timeout_sec=300.0,
        ),
    ]


def build_full_real_dag(goal: str) -> list[DAGNode]:
    """Three live nodes: NotebookLM research -> Gemini design -> Gemini impl.

    Node 2 sees node 1's research artifact inlined (new Gemini chat).  Node 3
    continues node 2's conversation (`conv_from_dependency`), so the design is
    in context rather than re-inlined.
    """
    return [
        DAGNode(
            node_id="node_1_nlm",
            adapter_name="notebooklm_mcp",
            task_type="research",
            prompt=(
                f"研究问题：{goal}。请基于本笔记本的来源，输出一份结构化调研摘要："
                "1) 与本问题相关的关键事实；2) 可直接采用的实现建议；3) 来源中的限制或风险。"
                "只依据来源作答；来源未覆盖的部分明确写“来源未覆盖”。"
            ),
            output_key="research_md",
            depends_on=[],
            poll_interval_sec=1.0,
            timeout_sec=300.0,
        ),
        DAGNode(
            node_id="node_2_design",
            adapter_name="gemini_web",
            task_type="design_note",
            prompt=(
                f"总体目标：{goal}。请阅读上游 research_md 调研摘要，"
                "用不超过 250 字给出一个 Python 函数 "
                "retry_call(fn, attempts=3, base_delay=0.5) 的设计要点"
                "（指数退避、异常分类、日志、返回值），并说明哪些要点来自调研、"
                "哪些是补充。不要写代码，只给要点。"
            ),
            output_key="design_md",
            depends_on=["node_1_nlm"],
            poll_interval_sec=1.0,
            timeout_sec=300.0,
        ),
        DAGNode(
            node_id="node_3_impl",
            adapter_name="gemini_web",
            task_type="implementation",
            prompt=(
                "接上文：先用一行输出 `# design-recall: <不超过 30 字，复述上文设计里"
                "对退避与异常分类的要求>`，这一行用于证明你确实看到了上文设计；"
                "然后再写出完整可运行的 retry_call 实现："
                "Python 3.10+、仅标准库、指数退避、只重试指定异常、带 logging，"
                "并附 __main__ 自测。自测必须能被 `python <文件>` 直接运行通过："
                "禁止在嵌套函数里用 nonlocal 引用 __main__ 块中的变量（会 SyntaxError），"
                "计数器请用 list 或类实例。design-recall 之后只输出一个 ```python "
                "代码块，不要解释。"
            ),
            output_key="impl_md",
            depends_on=["node_2_design"],
            params={"conv_from_dependency": True},
            poll_interval_sec=1.0,
            timeout_sec=300.0,
        ),
    ]


def build_agy_smoke_dag(goal: str) -> list[DAGNode]:
    """One real agy node: proves AntigravityCLIAdapter drives the live CLI."""
    return [
        DAGNode(
            node_id="node_agy_smoke",
            adapter_name="antigravity",
            task_type="smoke",
            prompt="reply OK only",
            output_key="agy_smoke_md",
            depends_on=[],
            poll_interval_sec=1.0,
            timeout_sec=180.0,
        )
    ]


def build_nlm_smoke_dag(goal: str) -> list[DAGNode]:
    """One real NotebookLM MCP node over stdio JSON-RPC."""
    return [
        DAGNode(
            node_id="node_nlm_smoke",
            adapter_name="notebooklm_mcp",
            task_type="research",
            prompt="用一句话概括这个笔记本的主题。",
            output_key="nlm_research_md",
            depends_on=[],
            poll_interval_sec=1.0,
            timeout_sec=180.0,
        )
    ]


def terminal_human_hook(node_id: str, reason: str, remediation: str) -> bool:
    print("\n" + "=" * 64)
    print(f"[CIRCUIT BREAKER / HUMAN-IN-THE-LOOP] 节点已暂停: {node_id}")
    print(f"原因: {reason}")
    print(f"处理建议: {remediation}")
    print("=" * 64 + "\n")
    return False  # Pause run cleanly so user can inspect and resume with --resume


async def async_main() -> int:
    parser = argparse.ArgumentParser(description="Run Normalized Multi-Tool Harness (Pro Edition)")
    parser.add_argument("--config", default=str(ROOT / "configs" / "pro_config.json"))
    parser.add_argument("--mode", choices=["dry-run", "gemini-real", "full-real", "agy-real", "nlm-real", "stage1", "stage2", "stage3"], default="dry-run")
    parser.add_argument("--run-id", default="pro_demo_001")
    parser.add_argument("--goal", default="验证 Google AI Pro 多工具归一化 Harness 闭环")
    parser.add_argument("--resume", action="store_true", help="Resume a previously paused run_id")
    parser.add_argument("--simulate-breaker", action="store_true", help="Simulate CDP CAPTCHA pause in dry-run")
    parser.add_argument(
        "--break-conv",
        action="store_true",
        help="gemini-real: give node 2 an invalid conv id to drill the circuit breaker",
    )
    parser.add_argument("--breaker-max", type=int, default=None, help="Override max_consecutive_failures")
    parser.add_argument("--page-new", action="store_true", help="gemini-real: create node 1 via a real tab")
    args = parser.parse_args()

    cfg = json.loads(Path(args.config).read_text(encoding="utf-8-sig"))
    workspace_dir = (ROOT / cfg["workspace_dir"]).resolve()
    blackboard = Blackboard(workspace_dir=workspace_dir, run_id=args.run_id)
    artifacts_tmp = blackboard.run_dir / "adapter_staging"

    adapters = build_adapters(args.mode, cfg, artifacts_tmp, args.simulate_breaker)
    breaker_cfg = cfg.get("circuit_breaker", {})
    breaker_max = args.breaker_max if args.breaker_max is not None else int(
        breaker_cfg.get("max_consecutive_failures", 2)
    )
    scheduler = DAGScheduler(
        adapters=adapters,
        blackboard=blackboard,
        breaker=CircuitBreakerPolicy(
            max_consecutive_failures=breaker_max,
            retry_backoff_sec=float(breaker_cfg.get("retry_backoff_sec", 1.0)),
            pause_on_human_required=bool(breaker_cfg.get("pause_on_human_required", True)),
        ),
        on_human_needed=terminal_human_hook,
    )

    if args.mode == "gemini-real":
        nodes = build_gemini_real_dag(
            args.goal, break_conv=args.break_conv, page_new=args.page_new
        )
    elif args.mode == "full-real":
        nodes = build_full_real_dag(args.goal)
    elif args.mode == "agy-real":
        nodes = build_agy_smoke_dag(args.goal)
    elif args.mode == "nlm-real":
        nodes = build_nlm_smoke_dag(args.goal)
    else:
        nodes = build_default_dag(args.goal)
    result = await scheduler.run(nodes, resume=args.resume)

    print(f"\n[HARNESS] run_id={result.run_id} status={result.status}")
    for nid, rec in result.records.items():
        print(f"  - {nid}: {rec.status} (attempts={rec.attempts}) -> {rec.output_path or rec.error}")
    if args.mode in ("gemini-real", "full-real"):
        print("\n[CONV HANDOFF]")
        for key in ("design_md__meta", "impl_md__meta"):
            if blackboard.has(key):
                meta = json.loads(
                    Path(blackboard.get(key).path).read_text(encoding="utf-8")
                )
                print(
                    f"  {key}: conv={meta.get('conv')} mode={meta.get('mode')} "
                    f"reused={meta.get('conv_reused')} "
                    f"fallback={meta.get('inline_fallback')} "
                    f"saved_chars={meta.get('artifact_chars_saved')} "
                    f"elapsed={meta.get('elapsed_sec')}s attempts={meta.get('attempts')}"
                )
    print(f"State file: {result.state_file}")
    print(f"Blackboard: {result.blackboard_manifest}")
    return 0 if result.status == "completed" else 2


if __name__ == "__main__":
    raise SystemExit(asyncio.run(async_main()))
