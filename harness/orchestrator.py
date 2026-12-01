"""Unified entry point: one sentence -> Gemini routes -> online/offline -> summary.

The orchestrator deliberately reuses the existing pieces instead of rewriting
them:

* `DAGScheduler` runs both phases (plan, then execution) and gives us parallel
  online branches, serial offline branches, retries, and state checkpoints.
* `Blackboard` is the only handoff channel; Gemini and Antigravity exchange
  artifact paths, not pasted text.
* `GeminiCooperAdapter` is the planner / online worker / final summarizer.
* `AntigravityCLIAdapter` executes offline tasks (or `MockToolAdapter` in the
  mock run, which never touches the repository).

Phase topology
--------------
    route_plan (Gemini)
        |
        +--> online o1 --------+
        +--> online o2 --------+--> final_summary (Gemini)
        +--> offline f1 -> f2 -+
             (serial chain, one agy call per task)
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from harness import (  # noqa: E402
    Blackboard,
    CircuitBreakerPolicy,
    DAGNode,
    DAGScheduler,
    RunResult,
)
from harness.protocol import ToolAdapter  # noqa: E402
from harness.router import (  # noqa: E402
    OfflineTask,
    RoutePlan,
    RoutePlanParseError,
    Router,
)

OfflineAdapterFactory = Callable[[OfflineTask, int], ToolAdapter | None]

PLAN_NODE_ID = "route_plan"
REPAIR_NODE_ID = "route_plan_repair"
SUMMARY_NODE_ID = "final_summary"
PLAN_OUTPUT_KEY = "route_plan_md"
REPAIR_OUTPUT_KEY = "route_plan_repaired_md"
SUMMARY_OUTPUT_KEY = "final_summary_md"


class OrchestrationError(RuntimeError):
    pass


@dataclass
class GeminiRawOutput:
    """One Gemini node's answer, preserved byte-for-byte for verbatim display."""

    node_id: str
    path: str
    text: str
    sha256: str
    exact: bool = True


@dataclass
class OrchestrationResult:
    run_id: str
    request: str
    plan: RoutePlan
    plan_raw: str
    phase_plan: RunResult
    phase_exec: RunResult | None
    final_summary: str
    final_summary_path: str
    report_path: str
    elapsed_sec: float
    gemini_raw_outputs: list[GeminiRawOutput] = field(default_factory=list)


def _offline_prompt(task: OfflineTask) -> str:
    return f"""你正在执行主 agent 规划好的一项线下任务，请直接动手完成。

工作目录：{task.cwd}
边界：只允许在该目录内创建/修改文件，不要动其他目录，不要改无关文件。

## 任务
{task.instruction}

## 验收标准
{task.acceptance}

## 执行要求
1. 直接执行，不要只给建议或代码片段。
2. 完成后运行验收命令，保留关键输出。
3. 最后用 3-5 行汇报：改了哪些文件、跑了什么命令、退出码/关键输出、验收是否通过。
"""


def _summary_prompt(request: str) -> str:
    return f"""你是主 agent（Gemini）。用户只说了这一句话：
{request}

编排器已把任务拆成线上（你 / NotebookLM）与线下（Antigravity）两部分，上游产物已附在本提示中。
请做最终汇总：
1. 哪些工作由线上完成、哪些由 Antigravity 线下完成（逐项对应）。
2. 线下任务是否满足验收标准；引用产物里的命令、输出、文件证据。
3. 若失败或证据不足，明确说失败在哪一步，并给出下一条可直接执行的修复指令。
4. 简洁中文，不要编造产物中不存在的结果。
"""


class UnifiedOrchestrator:
    def __init__(
        self,
        adapters: dict[str, ToolAdapter],
        blackboard: Blackboard,
        workdir: Path,
        router: Router,
        planner_adapter: str = "gemini_web",
        summarizer_adapter: str | None = None,
        online_adapter_map: dict[str, str] | None = None,
        offline_adapter: str = "antigravity",
        offline_factory: OfflineAdapterFactory | None = None,
        allow_plan_repair: bool = True,
        on_human_needed=None,
    ) -> None:
        self.adapters = adapters
        self.blackboard = blackboard
        self.workdir = Path(workdir).resolve()
        self.router = router
        self.planner_adapter = planner_adapter
        self.summarizer_adapter = summarizer_adapter or planner_adapter
        self.online_adapter_map = online_adapter_map or {
            "gemini": "gemini_web",
            "notebooklm": "notebooklm_mcp",
        }
        self.offline_adapter = offline_adapter
        self.offline_factory = offline_factory
        self.allow_plan_repair = allow_plan_repair
        self.on_human_needed = on_human_needed
        self._scheduler = DAGScheduler(
            adapters=self.adapters,
            blackboard=self.blackboard,
            breaker=CircuitBreakerPolicy(max_consecutive_failures=1, retry_backoff_sec=0.5),
            on_human_needed=on_human_needed,
        )

    # ------------------------------------------------------------------
    # phase 1: plan
    # ------------------------------------------------------------------
    async def _plan(self, request: str) -> tuple[RoutePlan, str, RunResult]:
        node = DAGNode(
            node_id=PLAN_NODE_ID,
            adapter_name=self.planner_adapter,
            task_type="route_plan",
            prompt=self.router.build_prompt(request),
            output_key=PLAN_OUTPUT_KEY,
            depends_on=[],
            params={"task_mode": True},
            poll_interval_sec=1.0,
            timeout_sec=360.0,
        )
        result = await self._scheduler.run([node])
        if result.status != "completed":
            rec = result.records[PLAN_NODE_ID]
            raise OrchestrationError(
                f"规划节点未完成: status={rec.status} error={rec.error or '(none)'}"
            )
        raw = Path(self.blackboard.get(PLAN_OUTPUT_KEY).path).read_text(
            encoding="utf-8", errors="replace"
        )
        try:
            return self.router.parse(raw, request), raw, result
        except RoutePlanParseError as first_error:
            if not self.allow_plan_repair:
                raise
            print(f"[ROUTER] 首次 JSON 解析失败，发起一次修复轮: {first_error}", flush=True)
            repair = DAGNode(
                node_id=REPAIR_NODE_ID,
                adapter_name=self.planner_adapter,
                task_type="route_plan_repair",
                prompt=self.router.build_repair_prompt(request, raw, str(first_error)),
                output_key=REPAIR_OUTPUT_KEY,
                depends_on=[],
                params={"task_mode": True},
                poll_interval_sec=1.0,
                timeout_sec=360.0,
            )
            repaired = await self._scheduler.run([repair], resume=True)
            if repaired.status != "completed":
                raise OrchestrationError(
                    f"JSON 修复轮也未完成: {repaired.records[REPAIR_NODE_ID].error}"
                ) from first_error
            raw2 = Path(self.blackboard.get(REPAIR_OUTPUT_KEY).path).read_text(
                encoding="utf-8", errors="replace"
            )
            try:
                plan = self.router.parse(raw2, request)
            except RoutePlanParseError as second_error:
                raise OrchestrationError(
                    "Gemini 在两轮内都没有给出可解析的路由 JSON。\n"
                    f"第一次: {first_error}\n第二次: {second_error}\n"
                    f"第二次原始输出:\n{raw2[:4000]}"
                ) from second_error
            return plan, raw2, repaired

    # ------------------------------------------------------------------
    # phase 2: build + execute DAG
    # ------------------------------------------------------------------
    def _offline_adapter_for(self, task: OfflineTask, index: int) -> str:
        if self.offline_factory is None:
            return self.offline_adapter
        adapter = self.offline_factory(task, index)
        if adapter is None:
            return self.offline_adapter
        name = f"antigravity_{index}_{task.id}"
        self.adapters[name] = adapter
        return name

    def _build_exec_nodes(self, plan: RoutePlan) -> list[DAGNode]:
        nodes: list[DAGNode] = []
        output_keys: list[str] = []

        for task in plan.online:
            adapter_name = self.online_adapter_map.get(task.kind, "gemini_web")
            if adapter_name not in self.adapters:
                raise OrchestrationError(
                    f"路由把任务 {task.id} 分给 {task.kind}，但适配器 "
                    f"`{adapter_name}` 没有注册。"
                )
            key = f"online_{task.id}"
            nodes.append(
                DAGNode(
                    node_id=f"online_{task.id}",
                    adapter_name=adapter_name,
                    task_type=f"online_{task.kind}",
                    prompt=task.instruction,
                    output_key=key,
                    depends_on=[],
                    params={"task_mode": True} if adapter_name == "gemini_web" else {},
                    poll_interval_sec=1.0,
                    timeout_sec=360.0,
                )
            )
            output_keys.append(key)

        for index, task in enumerate(plan.offline):
            adapter_name = self._offline_adapter_for(task, index)
            node_id = f"offline_{task.id}"
            key = f"offline_{task.id}"
            nodes.append(
                DAGNode(
                    node_id=node_id,
                    adapter_name=adapter_name,
                    task_type="offline_execute",
                    prompt=_offline_prompt(task),
                    output_key=key,
                    # agy tasks touch the same workspace: run them serially in
                    # the exact order Gemini planned, never concurrently.
                    depends_on=[f"offline_{plan.offline[index - 1].id}"] if index else [],
                    params={"cwd": task.cwd, "acceptance": task.acceptance},
                    poll_interval_sec=1.0,
                    timeout_sec=600.0,
                )
            )
            output_keys.append(key)

        if not output_keys:
            raise OrchestrationError("路由计划没有任何可执行任务。")

        nodes.append(
            DAGNode(
                node_id=SUMMARY_NODE_ID,
                adapter_name=self.summarizer_adapter,
                task_type="final_summary",
                prompt=_summary_prompt(plan.request),
                output_key=SUMMARY_OUTPUT_KEY,
                depends_on=[n.node_id for n in nodes],
                params={"task_mode": True},
                poll_interval_sec=1.0,
                timeout_sec=360.0,
            )
        )
        return nodes

    # ------------------------------------------------------------------
    # raw Gemini output preservation
    # ------------------------------------------------------------------
    def _node_meta(self, output_key: str) -> dict:
        meta_key = f"{output_key}__meta"
        if not self.blackboard.has(meta_key):
            return {}
        try:
            return json.loads(
                Path(self.blackboard.get(meta_key).path).read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            return {}

    def _is_gemini_adapter(self, adapter_name: str) -> bool:
        adapter = self.adapters.get(adapter_name)
        return getattr(adapter, "name", "") == "gemini_web"

    def _collect_gemini_raw(
        self,
        phase_plan: RunResult,
        phase_exec: RunResult | None,
        nodes: dict[str, DAGNode],
    ) -> list[GeminiRawOutput]:
        """Collect every Gemini node's answer file, without rewriting it.

        The adapter stores the untouched answer in ``<job>.raw.md`` and puts its
        path in the node metadata.  We copy that file into ``artifacts/`` under
        ``<output_key>__raw`` so the path survives any staging cleanup, and keep
        the text in memory only for CLI display.
        """
        blocks: list[GeminiRawOutput] = []

        def add(node_id: str, output_key: str, rec, adapter_name: str) -> None:
            if not self._is_gemini_adapter(adapter_name):
                return
            meta = self._node_meta(output_key)
            raw_path = str(meta.get("raw_answer_path") or "").strip()
            exact = bool(raw_path)
            if not raw_path and rec is not None:
                raw_path = rec.output_path
            if not raw_path or not Path(raw_path).exists():
                return
            try:
                raw_bytes = Path(raw_path).read_bytes()
                text = raw_bytes.decode("utf-8", errors="replace")
            except OSError:
                return
            ref = self.blackboard.register_file(
                key=f"{output_key}__raw",
                path=Path(raw_path),
                producer=f"{node_id}:gemini:raw",
            )
            blocks.append(
                GeminiRawOutput(
                    node_id=node_id,
                    path=ref.path,
                    text=text,
                    sha256=hashlib.sha256(raw_bytes).hexdigest(),
                    exact=exact,
                )
            )

        add(
            PLAN_NODE_ID,
            PLAN_OUTPUT_KEY,
            phase_plan.records.get(PLAN_NODE_ID),
            self.planner_adapter,
        )
        if self.blackboard.has(REPAIR_OUTPUT_KEY):
            add(
                REPAIR_NODE_ID,
                REPAIR_OUTPUT_KEY,
                phase_plan.records.get(REPAIR_NODE_ID),
                self.planner_adapter,
            )
        if phase_exec is not None:
            for node_id, rec in phase_exec.records.items():
                node = nodes.get(node_id)
                if node is None:
                    continue
                add(node_id, node.output_key, rec, node.adapter_name)
        return blocks

    async def run(self, request: str) -> OrchestrationResult:
        started = time.time()
        if not request.strip():
            raise OrchestrationError("用户请求为空。")

        print(f"[1/3] Gemini 规划中 (adapter={self.planner_adapter}) ...", flush=True)
        plan, raw, phase_plan = await self._plan(request)
        print(
            f"[1/3] 规划完成: online={len(plan.online)} offline={len(plan.offline)} "
            f"raw_chars={len(raw)} diagnostics={len(plan.diagnostics)}",
            flush=True,
        )

        self.blackboard.write_json_artifact(
            key="route_plan_json",
            filename="route_plan.json",
            data=plan.to_dict(),
            producer="router:validation",
        )

        print("[2/3] 执行 DAG（online 并行，offline 串行）...", flush=True)
        exec_nodes = self._build_exec_nodes(plan)
        node_by_id = {n.node_id: n for n in exec_nodes}
        phase_exec = await self._scheduler.run(exec_nodes, resume=True)

        final_summary = ""
        final_path = ""
        if self.blackboard.has(SUMMARY_OUTPUT_KEY):
            final_path = self.blackboard.get(SUMMARY_OUTPUT_KEY).path
            final_summary = Path(final_path).read_text(encoding="utf-8", errors="replace")

        gemini_raw_outputs = self._collect_gemini_raw(phase_plan, phase_exec, node_by_id)

        report = {
            "run_id": self.blackboard.run_id,
            "request": request,
            "workdir": str(self.workdir),
            "plan": plan.to_dict(),
            "phase_plan_status": phase_plan.status,
            "phase_exec_status": phase_exec.status,
            "nodes": {
                nid: asdict(rec) for nid, rec in phase_exec.records.items()
            },
            "gemini_raw_outputs": [
                {
                    "node_id": block.node_id,
                    "path": block.path,
                    "sha256": block.sha256,
                    "chars": len(block.text),
                    "exact": block.exact,
                }
                for block in gemini_raw_outputs
            ],
            "final_summary_path": final_path,
            "elapsed_sec": round(time.time() - started, 1),
        }
        report_ref = self.blackboard.write_json_artifact(
            key="orchestration_report",
            filename="orchestration_report.json",
            data=report,
            producer="orchestrator",
        )
        return OrchestrationResult(
            run_id=self.blackboard.run_id,
            request=request,
            plan=plan,
            plan_raw=raw,
            phase_plan=phase_plan,
            phase_exec=phase_exec,
            final_summary=final_summary,
            final_summary_path=final_path,
            report_path=report_ref.path,
            elapsed_sec=round(time.time() - started, 1),
            gemini_raw_outputs=gemini_raw_outputs,
        )


# ----------------------------------------------------------------------
# mock wiring (no repo writes, deterministic messy Gemini JSON)
# ----------------------------------------------------------------------
MOCK_PLAN_ANSWER = r"""好的，我先把任务分一下：写文件和运行必须在本机完成，所以归 offline；实现要点和结果解释归 online。

```json
{
  "summary": "写 hello.py 和运行它必须线下落地，交给 Antigravity；实现要点与结果解读在线上完成。",
  "online": [
    {
      "id": "o1",
      "kind": "gemini",
      "instruction": "给出 hello.py 的最小实现要点（打印“你好”），以及运行验收清单。不要创建文件。",
    }
  ],
  "offline": [
    {
      "id": "f1",
      "instruction": "在当前目录创建 hello.py，内容为 print(\"你好\")，然后运行 python hello.py 验证输出。",
      "cwd": ".",
      "acceptance": "hello.py 存在；python hello.py 退出码 0，stdout 包含“你好”；不改动其他文件。",
    }
  ]
}
```

以上是我的路由判断。"""

MOCK_SUMMARY_ANSWER = """# 最终汇总（mock）

- 线上（Gemini mock）：已给出实现要点与验收清单。
- 线下（Antigravity mock）：已接收 `hello.py` 创建 + 运行命令，未真实改动仓库。
- 验收：mock 产物用于验证路由与指令传递；真实执行需 `--mode real`。
"""


def build_mock_adapters(
    stale_dir: Path,
    plan_answer: str = MOCK_PLAN_ANSWER,
    summary_answer: str = MOCK_SUMMARY_ANSWER,
) -> tuple[dict[str, ToolAdapter], Router, dict]:
    from harness.adapters import MockToolAdapter

    adapters: dict[str, ToolAdapter] = {
        "gemini_plan": MockToolAdapter(
            "gemini_web", stale_dir / "mock_plan", simulated_delay_sec=0.05,
            canned_response=plan_answer,
        ),
        "gemini_summary": MockToolAdapter(
            "gemini_web", stale_dir / "mock_summary", simulated_delay_sec=0.05,
            canned_response=summary_answer,
        ),
        "antigravity": MockToolAdapter(
            "antigravity", stale_dir / "mock_agy", simulated_delay_sec=0.05
        ),
        "notebooklm_mcp": MockToolAdapter(
            "notebooklm_mcp", stale_dir / "mock_nlm", simulated_delay_sec=0.05
        ),
    }
    router = Router(
        default_cwd=Path.cwd(),
        online_tools=("gemini",),
        offline_tool="Antigravity (agy CLI, mock)",
    )
    return adapters, router, {
        "planner_adapter": "gemini_plan",
        "summarizer_adapter": "gemini_summary",
        "online_adapter_map": {"gemini": "gemini_summary", "notebooklm": "notebooklm_mcp"},
        "allow_plan_repair": False,
    }


# ----------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------
def _load_config(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def default_config_path() -> Path:
    """配置查找顺序：$HARNESS_CONFIG > configs/local_config.json > configs/pro_config.json。

    configs/local* 已在 .gitignore 里，个人路径放 local_config.json，不要改 pro_config.json。
    """
    env = os.environ.get("HARNESS_CONFIG", "").strip()
    if env:
        return Path(os.path.expandvars(env)).expanduser()
    local = ROOT / "configs" / "local_config.json"
    if local.is_file():
        return local
    return ROOT / "configs" / "pro_config.json"


def resolve_workspace(cfg: dict) -> Path:
    """workspace_dir 支持 ~ / %VAR%；相对路径基于仓库根目录（非可编辑安装时基于当前目录）。"""
    ws = Path(_expand(cfg.get("workspace_dir") or "./harness_workspace"))
    if not ws.is_absolute():
        base = ROOT if (ROOT / "configs").is_dir() else Path.cwd()
        ws = base / ws
    return ws.resolve()


def _expand(value: str) -> str:
    """展开 ~ 与 %VAR%/$VAR，让配置里不必写死某台机器的绝对路径。"""
    return os.path.expanduser(os.path.expandvars(str(value))) if value else ""


def resolve_agy_binary(cfg: dict, override: str | None = None) -> str:
    """--agy-binary > $HARNESS_AGY_BINARY > config.cli_binary > "agy"（从 PATH 找）。"""
    value = (
        override
        or os.environ.get("HARNESS_AGY_BINARY", "").strip()
        or cfg.get("adapters", {}).get("antigravity", {}).get("cli_binary", "")
        or "agy"
    )
    return _expand(value)


class ConfigError(RuntimeError):
    """配置缺失或错误；CLI 捕获后打印到 stderr 并以退出码 2 结束。"""


def resolve_cooper_py(cfg: dict, override: str | None = None) -> Path:
    """--cooper-py > $HARNESS_COOPER_PY > config.gemini_web.cooper_py。

    cooper.py 是外部脚本，不随本仓库分发；找不到时给出明确的报错。
    """
    value = (
        override
        or os.environ.get("HARNESS_COOPER_PY", "").strip()
        or cfg.get("adapters", {}).get("gemini_web", {}).get("cooper_py", "")
    )
    if not value:
        raise ConfigError(
            "real 模式需要 cooper.py（Gemini 网页客户端，不在本仓库里）。\n"
            "请用 --cooper-py <路径>、环境变量 HARNESS_COOPER_PY，"
            "或在 configs/local_config.json 的 adapters.gemini_web.cooper_py 里指定。"
        )
    path = Path(_expand(value))
    if not path.is_file():
        raise ConfigError(f"找不到 cooper.py：{path}")
    return path


def build_real_adapters(
    cfg: dict,
    workdir: Path,
    staging: Path,
    enable_notebooklm: bool,
    agy_binary: str | None = None,
    cooper_py: str | None = None,
) -> tuple[dict[str, ToolAdapter], dict]:
    from harness.adapters import (
        AntigravityCLIAdapter,
        GeminiCooperAdapter,
        NotebookLMMCPAdapter,
    )

    acfg = cfg["adapters"]
    gcfg = acfg["gemini_web"]
    gemini = GeminiCooperAdapter(
        cooper_py=resolve_cooper_py(cfg, cooper_py),
        output_dir=staging / "gemini",
        conv_id=gcfg.get("conv_id", ""),
        timeout_sec=int(gcfg.get("timeout_sec", 240)),
        max_artifact_chars=int(gcfg.get("max_artifact_chars", 12000)),
        cdp_probe_url=gcfg["cdp_url"].rstrip("/") + "/json/version",
        conv_mode=gcfg.get("conv_mode", "pure"),
        task_mode=bool(gcfg.get("task_mode", True)),
    )
    adapters: dict[str, ToolAdapter] = {"gemini_web": gemini}
    if enable_notebooklm:
        ncfg = acfg["notebooklm_mcp"]
        server_command = ncfg["server_command"]
        if isinstance(server_command, list):
            server_command = [_expand(part) for part in server_command]
        adapters["notebooklm_mcp"] = NotebookLMMCPAdapter(
            server_command=server_command,
            output_dir=staging / "notebooklm",
            cookie_storage_path=Path(_expand(ncfg["cookie_storage_path"])),
            default_notebook_id=ncfg.get("default_notebook_id", ""),
            tool_name=ncfg.get("tool_name", "ask_notebook"),
        )
    agy = AntigravityCLIAdapter(
        repo_dir=workdir,
        output_dir=staging / "antigravity_probe",
        cli_binary=resolve_agy_binary(cfg, agy_binary),
        extra_args=["--print", "--dangerously-skip-permissions"],
        capture_git_diff=False,
    )
    adapters["antigravity"] = agy
    return adapters, {
        "planner_adapter": "gemini_web",
        "summarizer_adapter": "gemini_web",
        "allow_plan_repair": True,
    }


def _real_offline_factory(
    cfg: dict, staging: Path, agy_binary: str | None
) -> OfflineAdapterFactory:
    from harness.adapters import AntigravityCLIAdapter

    def factory(task: OfflineTask, index: int) -> ToolAdapter:
        return AntigravityCLIAdapter(
            repo_dir=Path(task.cwd),
            output_dir=staging / f"antigravity_{index}",
            cli_binary=resolve_agy_binary(cfg, agy_binary),
            extra_args=["--print", "--dangerously-skip-permissions"],
            capture_git_diff=False,
        )

    return factory


def _human_hook(node_id: str, reason: str, remediation: str) -> bool:
    print("\n" + "=" * 64, flush=True)
    print(f"[CIRCUIT BREAKER] {node_id}: {reason}", flush=True)
    print(f"[REMEDIATION] {remediation}", flush=True)
    print("=" * 64 + "\n", flush=True)
    return False


def _print_plan(plan: RoutePlan) -> None:
    print("\n[ROUTE PLAN]", flush=True)
    print(f"  summary: {plan.rationale or '(empty)'}", flush=True)
    print(f"  online ({len(plan.online)}):", flush=True)
    for t in plan.online:
        print(f"    - {t.id} [{t.kind}] {t.instruction}", flush=True)
    print(f"  offline ({len(plan.offline)}):", flush=True)
    for t in plan.offline:
        print(f"    - {t.id} cwd={t.cwd}", flush=True)
        print(f"      instruction: {t.instruction}", flush=True)
        print(f"      acceptance: {t.acceptance}", flush=True)
        if t.why_offline:
            print(f"      why_offline: {t.why_offline}", flush=True)
    if plan.diagnostics:
        print("  parse diagnostics:", flush=True)
        for d in plan.diagnostics:
            print(f"    - {d}", flush=True)


def _print_gemini_raw_blocks(blocks: list[GeminiRawOutput]) -> None:
    """Print Gemini answers verbatim, in the plugin's requested block format."""
    print("\n[GEMINI RAW OUTPUTS] 以下为 Gemini 各节点原始输出（逐字未改）", flush=True)
    if not blocks:
        print("  (no Gemini raw output found)", flush=True)
        return
    for block in blocks:
        print(
            f"\n[GEMINI NODE] {block.node_id} path={block.path} "
            f"sha256={block.sha256[:16]} exact={block.exact}",
            flush=True,
        )
        print("=== 调用 Gemini ===", flush=True)
        sys.stdout.write(block.text)
        if not block.text.endswith("\n"):
            sys.stdout.write("\n")
        print("===", flush=True)


async def _amain() -> int:
    parser = argparse.ArgumentParser(description="Unified Gemini -> Antigravity orchestrator")
    parser.add_argument("--request", default=None, help="用户的一句话（--usage 时不需要）")
    parser.add_argument(
        "--usage",
        action="store_true",
        help="查询 Antigravity 本地额度（零 token）后退出（等价于 python -m harness.usage）",
    )
    parser.add_argument("--mode", choices=["mock", "real"], default="mock")
    parser.add_argument("--workdir", default=str(Path.cwd()))
    parser.add_argument("--run-id", default="")
    parser.add_argument(
        "--config",
        default=None,
        help="配置文件；默认 $HARNESS_CONFIG > configs/local_config.json > configs/pro_config.json",
    )
    parser.add_argument("--cooper-py", default=None)
    parser.add_argument("--agy-binary", default=None)
    parser.add_argument("--enable-notebooklm", action="store_true")
    parser.add_argument("--show-raw", action="store_true", help="Print Gemini's raw planning answer")
    args = parser.parse_args()

    if args.usage:
        from harness.usage import main as usage_main

        # usage_main 内部自己 asyncio.run；当前已在事件循环里，放到线程跑。
        return await asyncio.to_thread(usage_main, [])
    if not args.request or not args.request.strip():
        parser.error("--request 不能为空（除非使用 --usage）")

    workdir = Path(args.workdir).expanduser().resolve()
    if not workdir.is_dir():
        print(f"workdir 不存在: {workdir}", file=sys.stderr)
        return 2

    run_id = args.run_id.strip() or (
        f"unified_{args.mode}_{time.strftime('%Y%m%d_%H%M%S')}"
    )
    config_path = Path(args.config) if args.config else default_config_path()
    if not config_path.is_file():
        print(f"配置文件不存在: {config_path}", file=sys.stderr)
        if not (ROOT / "configs").is_dir():
            print(
                "harness 看起来不是用 `pip install -e .` 安装的，找不到仓库里的 configs 目录。\n"
                "请在仓库目录运行 `pip install -e .`，或用 --config / HARNESS_CONFIG 指定配置文件。",
                file=sys.stderr,
            )
        return 2
    cfg = _load_config(config_path)
    workspace = resolve_workspace(cfg)
    blackboard = Blackboard(workspace_dir=workspace, run_id=run_id)
    staging = blackboard.run_dir / "adapter_staging"

    online_tools = ("gemini", "notebooklm") if args.enable_notebooklm else ("gemini",)
    router = Router(
        default_cwd=workdir,
        allowed_root=workdir,
        online_tools=online_tools,
        offline_tool="Antigravity (agy CLI)",
    )

    if args.mode == "mock":
        adapters, _, wiring = build_mock_adapters(staging)
        # keep Router's cwd in sync with --workdir
        router.default_cwd = workdir
        router.allowed_root = workdir
        offline_factory = None
    else:
        try:
            adapters, wiring = build_real_adapters(
                cfg,
                workdir=workdir,
                staging=staging,
                enable_notebooklm=args.enable_notebooklm,
                agy_binary=args.agy_binary,
                cooper_py=args.cooper_py,
            )
        except ConfigError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        offline_factory = _real_offline_factory(cfg, staging, args.agy_binary)

    orchestrator = UnifiedOrchestrator(
        adapters=adapters,
        blackboard=blackboard,
        workdir=workdir,
        router=router,
        planner_adapter=wiring["planner_adapter"],
        summarizer_adapter=wiring["summarizer_adapter"],
        offline_adapter="antigravity",
        offline_factory=offline_factory,
        online_adapter_map=wiring.get("online_adapter_map"),
        allow_plan_repair=wiring["allow_plan_repair"],
        on_human_needed=_human_hook,
    )

    print(f"[ORCH] run_id={run_id} mode={args.mode} workdir={workdir}", flush=True)
    print(f"[ORCH] request={args.request}", flush=True)
    try:
        result = await orchestrator.run(args.request)
    except Exception as exc:  # noqa: BLE001
        print(f"[ORCH] FAILED: {type(exc).__name__}: {exc}", flush=True)
        return 1

    if args.show_raw:
        print("\n[GEMINI RAW PLAN OUTPUT]", flush=True)
        print(result.plan_raw, flush=True)

    _print_plan(result.plan)

    print("\n[EXECUTION]", flush=True)
    if result.phase_exec is not None:
        for nid, rec in result.phase_exec.records.items():
            if nid in (PLAN_NODE_ID, REPAIR_NODE_ID):
                continue
            print(
                f"  - {nid}: {rec.status} (attempts={rec.attempts}) "
                f"-> {rec.output_path or rec.error}",
                flush=True,
            )

    _print_gemini_raw_blocks(result.gemini_raw_outputs)

    print(f"\n[FINAL SUMMARY] path={result.final_summary_path or '(missing)'}", flush=True)
    print(result.final_summary or "(empty)", flush=True)
    print(f"\n[REPORT] {result.report_path}", flush=True)
    print(
        f"[DONE] status={result.phase_exec.status if result.phase_exec else 'n/a'} "
        f"elapsed={result.elapsed_sec}s",
        flush=True,
    )
    return 0 if result.phase_exec and result.phase_exec.status == "completed" else 2


def main() -> int:
    from harness._stdio import force_utf8_stdio

    force_utf8_stdio()
    return asyncio.run(_amain())


if __name__ == "__main__":
    raise SystemExit(main())
