"""Unified Normalization Interface (Protocol) for heterogeneous AI/dev tools.

All adapters — regardless of whether the underlying transport is CLI (Antigravity),
stdio MCP (NotebookLM), Google Drive queue (Colab), or Chrome CDP (Gemini Web /
Deep Research) — MUST implement the exact three async primitives:
  - submit(task_type, input_file_path, params) -> job_id
  - poll(job_id) -> JobStatus
  - fetch(job_id) -> output_artifact_path

Large text payloads are strictly forbidden in method arguments or return values;
all data exchange happens via filesystem paths managed by the Blackboard.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class JobState(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"


@dataclass(frozen=True)
class JobStatus:
    job_id: str
    status: JobState
    progress: float = 0.0  # 0.0 to 1.0
    message: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "status": self.status.value,
            "progress": self.progress,
            "message": self.message,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class HealthStatus:
    adapter_name: str
    healthy: bool
    reason: str = "ok"
    remediation: str = ""


class AdapterError(RuntimeError):
    """Raised when an adapter encounters a recoverable or fatal execution error."""


class HumanInterventionRequired(AdapterError):
    """Raised when human-in-the-loop intervention is needed (e.g., CAPTCHA, expired cookie)."""

    def __init__(self, adapter_name: str, reason: str, remediation: str = "") -> None:
        self.adapter_name = adapter_name
        self.reason = reason
        self.remediation = remediation
        super().__init__(f"[{adapter_name}] Human intervention required: {reason}")


class ToolAdapter(ABC):
    """Normalized base contract for every tool plugin."""

    name: str = "base"

    async def health_check(self) -> HealthStatus:
        """Check whether credentials, CLI binary, Drive mount, or CDP port are ready."""
        return HealthStatus(adapter_name=self.name, healthy=True)

    @abstractmethod
    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        """Submit an asynchronous job referencing a local input artifact file.

        Returns:
            job_id: Opaque job identifier used for poll() and fetch().
        """

    @abstractmethod
    async def poll(self, job_id: str) -> JobStatus:
        """Inspect current status and progress of a submitted job."""

    @abstractmethod
    async def fetch(self, job_id: str) -> Path:
        """Return the local filesystem path to the completed job's output artifact."""
