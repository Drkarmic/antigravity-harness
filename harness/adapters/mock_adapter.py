"""Deterministic Mock Adapter for dry-run validation & circuit-breaker testing."""

from __future__ import annotations

import asyncio
import json
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..protocol import AdapterError, HealthStatus, JobState, JobStatus, ToolAdapter


@dataclass
class _MockJob:
    job_id: str
    task_type: str
    input_file_path: Path
    output_path: Path
    ready_at: float
    should_fail_times: int = 0
    needs_human_once: bool = False


class MockToolAdapter(ToolAdapter):
    """Simulates any of the 5 Pro tools locally with configurable latency and failure modes."""

    def __init__(
        self,
        name: str,
        output_dir: Path,
        simulated_delay_sec: float = 0.2,
        fail_times: int = 0,
        trigger_needs_human_once: bool = False,
        canned_response: str | None = None,
    ) -> None:
        self.name = name
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.simulated_delay_sec = simulated_delay_sec
        self._remaining_failures = fail_times
        self._trigger_needs_human = trigger_needs_human_once
        self.canned_response = canned_response
        self._jobs: dict[str, _MockJob] = {}

    async def health_check(self) -> HealthStatus:
        return HealthStatus(adapter_name=self.name, healthy=True, reason="mock_ok")

    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        job_id = f"mock_{self.name}_{uuid.uuid4().hex[:8]}"
        ext = "json" if self.name == "colab_drive" or task_type == "benchmark" else "md"
        out_path = self.output_dir / f"{job_id}.{ext}"
        ready_at = asyncio.get_running_loop().time() + self.simulated_delay_sec
        self._jobs[job_id] = _MockJob(
            job_id=job_id,
            task_type=task_type,
            input_file_path=Path(input_file_path),
            output_path=out_path,
            ready_at=ready_at,
        )
        return job_id

    async def poll(self, job_id: str) -> JobStatus:
        job = self._jobs.get(job_id)
        if job is None:
            raise AdapterError(f"Unknown mock job_id: {job_id}")

        now = asyncio.get_running_loop().time()
        if now < job.ready_at:
            return JobStatus(job_id=job_id, status=JobState.RUNNING, progress=0.5, message="simulating")

        if self._trigger_needs_human:
            self._trigger_needs_human = False
            return JobStatus(
                job_id=job_id,
                status=JobState.NEEDS_HUMAN,
                progress=0.5,
                message=f"[{self.name}] 模拟风控验证码/Cookie失效",
                metadata={"remediation": "请模拟人工确认后使用 --resume 继续执行。"},
            )

        if self._remaining_failures > 0:
            self._remaining_failures -= 1
            return JobStatus(
                job_id=job_id,
                status=JobState.FAILED,
                progress=1.0,
                message=f"[{self.name}] simulated transient failure",
            )

        manifest = json.loads(job.input_file_path.read_text(encoding="utf-8"))
        deps = list(manifest.get("input_artifacts", {}).keys())

        if self.canned_response is not None:
            job.output_path.write_text(self.canned_response, encoding="utf-8")
        elif job.output_path.suffix == ".json":
            payload = {
                "adapter": self.name,
                "job_id": job_id,
                "task_type": job.task_type,
                "dependencies_received": deps,
                "metrics": {"throughput_rps": 142.5, "latency_p95_ms": 38.2, "ccu_used": 0.4},
                "mode": "dry-run",
            }
            job.output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
        else:
            content = (
                f"# [{self.name}] Dry-Run Artifact ({job_id})\n\n"
                f"- Task Type: `{job.task_type}`\n"
                f"- Instruction: {manifest.get('instruction', '')}\n"
                f"- Upstream Artifact Keys (Pass-by-Reference): `{deps}`\n\n"
                "## Result Summary\n"
                "Generated locally in dry-run mode to validate DAG topology and blackboard handoff.\n"
            )
            job.output_path.write_text(content, encoding="utf-8")

        return JobStatus(job_id=job_id, status=JobState.DONE, progress=1.0, message="done")

    async def fetch(self, job_id: str) -> Path:
        job = self._jobs.get(job_id)
        if job is None or not job.output_path.exists():
            raise AdapterError(f"Mock job {job_id} output not ready.")
        return job.output_path
