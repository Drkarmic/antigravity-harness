"""Google Colab Drive-Queue Normalized Adapter.

Uses a synced Google Drive folder (Google Drive for Desktop / rclone mount)
with a simple filesystem queue protocol:
  <drive_queue_dir>/
    pending/<job_id>.json     <- submitted by local Harness
    running/<job_id>.json     <- claimed by Colab Worker
    done/<job_id>.json        <- result metadata + artifact filename
    done/<job_id>_result.*    <- output artifact written by Colab Worker
    failed/<job_id>.json      <- error trace if execution failed

Google AI Pro benefit alignment:
- 5 TB Google Drive storage + 200 Colab Compute Units (CCUs) / month.
- Zero SSH/ngrok tunneling needed; works behind any corporate/campus firewall.
"""

from __future__ import annotations

import json
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..protocol import AdapterError, HealthStatus, JobState, JobStatus, ToolAdapter


class ColabDriveQueueAdapter(ToolAdapter):
    """Filesystem queue adapter for offloading heavy compute to a Colab Worker via Drive."""

    name = "colab_drive"

    def __init__(
        self,
        drive_queue_dir: Path,
        local_output_dir: Path,
        monthly_ccu_budget: int = 200,
    ) -> None:
        self.drive_queue_dir = Path(drive_queue_dir).expanduser().resolve()
        self.local_output_dir = Path(local_output_dir).resolve()
        self.monthly_ccu_budget = monthly_ccu_budget

        self.pending_dir = self.drive_queue_dir / "pending"
        self.running_dir = self.drive_queue_dir / "running"
        self.done_dir = self.drive_queue_dir / "done"
        self.failed_dir = self.drive_queue_dir / "failed"
        self.payloads_dir = self.drive_queue_dir / "payloads"

        self._output_paths: dict[str, Path] = {}

    def ensure_queue_dirs(self) -> None:
        for d in (
            self.pending_dir,
            self.running_dir,
            self.done_dir,
            self.failed_dir,
            self.payloads_dir,
            self.local_output_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)

    async def health_check(self) -> HealthStatus:
        if not self.drive_queue_dir.parent.exists():
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"Google Drive 本地同步根目录不存在: {self.drive_queue_dir.parent}",
                remediation=(
                    "请先挂载 Google Drive for Desktop（或 rclone），"
                    "并在 configs/local_config.json 中配置正确的 colab_drive.drive_queue_dir。"
                ),
            )
        self.ensure_queue_dirs()
        return HealthStatus(
            adapter_name=self.name,
            healthy=True,
            reason=f"queue_dir={self.drive_queue_dir}, pro_budget={self.monthly_ccu_budget} CCU/mo",
        )

    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        params = params or {}
        self.ensure_queue_dirs()
        job_id = f"colab_{uuid.uuid4().hex[:10]}"

        # Copy input manifest (and optional script file) into Drive payloads/ so Colab can read it.
        input_copy = self.payloads_dir / f"{job_id}_input.json"
        shutil.copy2(input_file_path, input_copy)

        script_rel = ""
        if "script_path" in params and params["script_path"]:
            src_script = Path(params["script_path"]).resolve()
            if not src_script.exists():
                raise AdapterError(f"Colab script not found: {src_script}")
            dst_script = self.payloads_dir / f"{job_id}_{src_script.name}"
            shutil.copy2(src_script, dst_script)
            script_rel = f"payloads/{dst_script.name}"

        job_spec = {
            "job_id": job_id,
            "task_type": task_type,
            "submitted_at": datetime.now(timezone.utc).isoformat(),
            "input_manifest_rel": f"payloads/{input_copy.name}",
            "script_rel": script_rel,
            "accelerator": params.get("accelerator", "T4"),
            "max_runtime_sec": params.get("max_runtime_sec", 600),
            "params": {k: v for k, v in params.items() if k != "script_path"},
        }

        tmp_file = self.pending_dir / f".{job_id}.json.tmp"
        final_file = self.pending_dir / f"{job_id}.json"
        tmp_file.write_text(json.dumps(job_spec, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_file.replace(final_file)
        return job_id

    async def poll(self, job_id: str) -> JobStatus:
        done_meta = self.done_dir / f"{job_id}.json"
        if done_meta.exists():
            meta = json.loads(done_meta.read_text(encoding="utf-8"))
            artifact_name = meta.get("artifact_filename", f"{job_id}_metrics.json")
            src_artifact = self.done_dir / artifact_name
            if not src_artifact.exists():
                return JobStatus(
                    job_id=job_id,
                    status=JobState.RUNNING,
                    progress=0.95,
                    message="Waiting for Drive sync of output artifact",
                )
            local_copy = self.local_output_dir / artifact_name
            shutil.copy2(src_artifact, local_copy)
            self._output_paths[job_id] = local_copy
            return JobStatus(
                job_id=job_id,
                status=JobState.DONE,
                progress=1.0,
                message="Colab job completed",
                metadata={"ccu_estimate": meta.get("ccu_estimate", 0.0)},
            )

        failed_meta = self.failed_dir / f"{job_id}.json"
        if failed_meta.exists():
            meta = json.loads(failed_meta.read_text(encoding="utf-8"))
            return JobStatus(
                job_id=job_id,
                status=JobState.FAILED,
                progress=1.0,
                message=meta.get("error", "Colab worker reported failure"),
            )

        running_meta = self.running_dir / f"{job_id}.json"
        if running_meta.exists():
            meta = json.loads(running_meta.read_text(encoding="utf-8"))
            return JobStatus(
                job_id=job_id,
                status=JobState.RUNNING,
                progress=float(meta.get("progress", 0.5)),
                message=meta.get("message", "Running on Colab GPU/TPU"),
            )

        if (self.pending_dir / f"{job_id}.json").exists():
            return JobStatus(
                job_id=job_id,
                status=JobState.PENDING,
                progress=0.1,
                message="Queued in Google Drive /jobs/pending/",
            )

        raise AdapterError(f"Colab job_id not found in any queue directory: {job_id}")

    async def fetch(self, job_id: str) -> Path:
        if job_id not in self._output_paths:
            raise AdapterError(f"Colab job {job_id} has not completed or synced locally.")
        return self._output_paths[job_id]
