"""Lightweight Async DAG Scheduler with Human-in-the-Loop Circuit Breaker.

Key features:
- Topological validation (cycle detection) before execution.
- Concurrent execution of independent DAG branches via asyncio.
- Strict Pass-by-Reference handoff through Blackboard input manifests.
- Circuit breaker: pauses a branch on `needs_human` (e.g., CAPTCHA / expired cookie)
  or when consecutive node failures exceed `max_consecutive_failures` (default: 2).
- Persistent state checkpointing (`run_state.json`) so paused runs can be resumed
  without re-running already completed nodes.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from .blackboard import Blackboard
from .protocol import (
    AdapterError,
    HumanInterventionRequired,
    JobState,
    ToolAdapter,
)


@dataclass
class DAGNode:
    node_id: str
    adapter_name: str
    task_type: str
    prompt: str
    output_key: str
    depends_on: list[str] = field(default_factory=list)
    params: dict[str, Any] = field(default_factory=dict)
    poll_interval_sec: float = 1.0
    timeout_sec: float = 900.0


@dataclass
class CircuitBreakerPolicy:
    max_consecutive_failures: int = 2
    retry_backoff_sec: float = 1.0
    pause_on_human_required: bool = True


@dataclass
class NodeExecutionRecord:
    node_id: str
    status: str  # pending | running | done | paused_human | failed
    attempts: int = 0
    job_id: str = ""
    output_path: str = ""
    error: str = ""
    remediation: str = ""
    updated_at: str = ""


@dataclass
class RunResult:
    run_id: str
    status: str  # completed | paused | failed
    records: dict[str, NodeExecutionRecord]
    state_file: Path
    blackboard_manifest: Path


HumanNotifyHook = Callable[[str, str, str], Awaitable[bool] | bool]


class DAGScheduler:
    """Executes a DAG of normalized ToolAdapter nodes over a shared Blackboard."""

    def __init__(
        self,
        adapters: dict[str, ToolAdapter],
        blackboard: Blackboard,
        breaker: CircuitBreakerPolicy | None = None,
        on_human_needed: HumanNotifyHook | None = None,
    ) -> None:
        self.adapters = adapters
        self.blackboard = blackboard
        self.breaker = breaker or CircuitBreakerPolicy()
        self.on_human_needed = on_human_needed
        self.state_path = self.blackboard.run_dir / "run_state.json"

    @staticmethod
    def validate_dag(nodes: list[DAGNode]) -> dict[str, DAGNode]:
        node_map: dict[str, DAGNode] = {}
        for n in nodes:
            if n.node_id in node_map:
                raise ValueError(f"Duplicate node_id in DAG: {n.node_id}")
            node_map[n.node_id] = n

        for n in nodes:
            for dep in n.depends_on:
                if dep not in node_map:
                    raise ValueError(f"Node '{n.node_id}' depends on unknown node '{dep}'")

        # Kahn's algorithm for cycle detection
        in_degree = {nid: len(n.depends_on) for nid, n in node_map.items()}
        dependents: dict[str, list[str]] = {nid: [] for nid in node_map}
        for n in nodes:
            for dep in n.depends_on:
                dependents[dep].append(n.node_id)

        queue = [nid for nid, deg in in_degree.items() if deg == 0]
        visited = 0
        while queue:
            cur = queue.pop(0)
            visited += 1
            for nxt in dependents[cur]:
                in_degree[nxt] -= 1
                if in_degree[nxt] == 0:
                    queue.append(nxt)

        if visited != len(nodes):
            raise ValueError("DAG contains a cycle; topological execution is impossible.")
        return node_map

    def _load_records(self, nodes: list[DAGNode]) -> dict[str, NodeExecutionRecord]:
        if self.state_path.exists():
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            loaded = {
                nid: NodeExecutionRecord(**rec)
                for nid, rec in raw.get("nodes", {}).items()
            }
            for n in nodes:
                if n.node_id not in loaded:
                    loaded[n.node_id] = NodeExecutionRecord(node_id=n.node_id, status="pending")
            return loaded
        return {n.node_id: NodeExecutionRecord(node_id=n.node_id, status="pending") for n in nodes}

    def _save_records(self, records: dict[str, NodeExecutionRecord], overall_status: str) -> None:
        payload = {
            "run_id": self.blackboard.run_id,
            "status": overall_status,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "nodes": {nid: rec.__dict__ for nid, rec in records.items()},
        }
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.state_path)

    async def _notify_human(self, node_id: str, reason: str, remediation: str) -> bool:
        """Invoke human-in-the-loop hook; return True if user resolved and wants immediate retry."""
        if self.on_human_needed is None:
            return False
        res = self.on_human_needed(node_id, reason, remediation)
        if asyncio.iscoroutine(res):
            return bool(await res)
        return bool(res)

    async def _execute_node(
        self,
        node: DAGNode,
        node_map: dict[str, DAGNode],
        records: dict[str, NodeExecutionRecord],
    ) -> None:
        rec = records[node.node_id]
        if rec.status == "done" and self.blackboard.has(node.output_key):
            return

        adapter = self.adapters.get(node.adapter_name)
        if adapter is None:
            rec.status = "failed"
            rec.error = f"Adapter '{node.adapter_name}' is not registered."
            rec.updated_at = datetime.now(timezone.utc).isoformat()
            self._save_records(records, "running")
            return

        # Pre-flight health check (catches expired NotebookLM cookie, missing CLI, closed CDP port)
        health = await adapter.health_check()
        if not health.healthy:
            should_retry = await self._notify_human(node.node_id, health.reason, health.remediation)
            if not should_retry:
                rec.status = "paused_human"
                rec.error = health.reason
                rec.remediation = health.remediation
                rec.updated_at = datetime.now(timezone.utc).isoformat()
                self._save_records(records, "paused")
                return

        dep_output_keys: list[str] = []
        for dep_id in node.depends_on:
            dep_output_keys.append(node_map[dep_id].output_key)
            # Adapter-level handles (e.g. Gemini conv_id) travel through the
            # blackboard as a sidecar artifact so downstream nodes can reuse
            # them without the scheduler knowing adapter internals.
            meta_key = f"{node_map[dep_id].output_key}__meta"
            if self.blackboard.has(meta_key):
                dep_output_keys.append(meta_key)
        input_manifest = self.blackboard.build_node_input_manifest(
            node_id=node.node_id,
            prompt=node.prompt,
            dependency_keys=dep_output_keys,
            extra={"task_type": node.task_type, "params": node.params},
        )

        consecutive_failures = 0
        while True:
            rec.status = "running"
            rec.attempts += 1
            rec.error = ""
            rec.remediation = ""
            rec.updated_at = datetime.now(timezone.utc).isoformat()
            self._save_records(records, "running")

            try:
                job_id = await adapter.submit(
                    task_type=node.task_type,
                    input_file_path=input_manifest,
                    params=node.params,
                )
                rec.job_id = job_id

                elapsed = 0.0
                while True:
                    status = await adapter.poll(job_id)
                    if status.status == JobState.DONE:
                        out_path = await adapter.fetch(job_id)
                        ref = self.blackboard.register_file(
                            key=node.output_key,
                            path=out_path,
                            producer=f"{node.node_id}:{node.adapter_name}",
                        )
                        rec.status = "done"
                        rec.output_path = ref.path
                        rec.updated_at = datetime.now(timezone.utc).isoformat()
                        if status.metadata:
                            self.blackboard.write_json_artifact(
                                key=f"{node.output_key}__meta",
                                filename=f"{node.node_id}_meta.json",
                                data=dict(status.metadata),
                                producer=f"{node.node_id}:{node.adapter_name}:meta",
                            )
                        self._save_records(records, "running")
                        return

                    if status.status == JobState.NEEDS_HUMAN:
                        remediation = str(status.metadata.get("remediation", "请人工处理后恢复运行"))
                        raise HumanInterventionRequired(node.adapter_name, status.message, remediation)

                    if status.status == JobState.FAILED:
                        raise AdapterError(status.message or f"Job {job_id} failed")

                    if elapsed >= node.timeout_sec:
                        raise AdapterError(f"Job {job_id} timed out after {node.timeout_sec}s")

                    await asyncio.sleep(node.poll_interval_sec)
                    elapsed += node.poll_interval_sec

            except HumanInterventionRequired as exc:
                should_retry = await self._notify_human(node.node_id, exc.reason, exc.remediation)
                if should_retry:
                    continue
                rec.status = "paused_human"
                rec.error = exc.reason
                rec.remediation = exc.remediation
                rec.updated_at = datetime.now(timezone.utc).isoformat()
                self._save_records(records, "paused")
                return

            except Exception as exc:  # noqa: BLE001
                consecutive_failures += 1
                rec.error = str(exc)
                rec.updated_at = datetime.now(timezone.utc).isoformat()
                if consecutive_failures > self.breaker.max_consecutive_failures:
                    remediation = (
                        f"节点 {node.node_id} 连续失败超过 {self.breaker.max_consecutive_failures} 次，"
                        "已触发熔断。请检查日志或修复环境后使用 --resume 恢复。"
                    )
                    should_retry = await self._notify_human(node.node_id, str(exc), remediation)
                    if should_retry:
                        consecutive_failures = 0
                        continue
                    rec.status = "paused_human" if self.breaker.pause_on_human_required else "failed"
                    rec.remediation = remediation
                    self._save_records(records, "paused" if rec.status == "paused_human" else "failed")
                    return
                await asyncio.sleep(self.breaker.retry_backoff_sec)

    async def run(self, nodes: list[DAGNode], resume: bool = False) -> RunResult:
        node_map = self.validate_dag(nodes)
        records = self._load_records(nodes) if resume else {
            n.node_id: NodeExecutionRecord(node_id=n.node_id, status="pending") for n in nodes
        }
        # Reset previously paused nodes to pending when resuming
        if resume:
            for rec in records.values():
                if rec.status == "paused_human":
                    rec.status = "pending"

        in_flight: dict[str, asyncio.Task[None]] = {}

        while True:
            # Schedule all runnable nodes whose dependencies are done
            for node in nodes:
                rec = records[node.node_id]
                if rec.status != "pending" or node.node_id in in_flight:
                    continue
                deps_done = all(records[d].status == "done" for d in node.depends_on)
                if deps_done:
                    in_flight[node.node_id] = asyncio.create_task(
                        self._execute_node(node, node_map, records)
                    )

            if not in_flight:
                break

            done_tasks, _ = await asyncio.wait(
                in_flight.values(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            for nid in list(in_flight.keys()):
                if in_flight[nid] in done_tasks:
                    in_flight.pop(nid)

        statuses = {r.status for r in records.values()}
        if all(r.status == "done" for r in records.values()):
            overall = "completed"
        elif "paused_human" in statuses:
            overall = "paused"
        else:
            overall = "failed"

        self._save_records(records, overall)
        return RunResult(
            run_id=self.blackboard.run_id,
            status=overall,
            records=records,
            state_file=self.state_path,
            blackboard_manifest=self.blackboard.manifest_path,
        )
