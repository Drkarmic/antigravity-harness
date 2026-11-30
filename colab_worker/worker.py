"""Lightweight Google Colab Worker polling Google Drive `/jobs/pending/`.

Usage inside a Google Colab notebook cell:
    from google.colab import drive
    drive.mount('/content/drive')
    !python /content/drive/MyDrive/harness_jobs/worker.py \
        --queue-dir /content/drive/MyDrive/harness_jobs \
        --poll-interval 5

Designed for Google AI Pro's 200 CCU/month + 5 TB Drive benefit:
- Claims jobs atomically by moving `pending/<job_id>.json` -> `running/<job_id>.json`.
- Executes either the attached Python script (`script_rel`) or a built-in diagnostic
  GPU/CPU benchmark, writing results to `done/<job_id>_metrics.json` and metadata to
  `done/<job_id>.json`.
"""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def detect_accelerator() -> dict[str, Any]:
    info: dict[str, Any] = {
        "python": platform.python_version(),
        "platform": platform.platform(),
        "gpu_available": False,
        "gpu_name": "none",
    }
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        if out:
            info["gpu_available"] = True
            info["gpu_name"] = out
    except Exception:
        pass
    return info


def process_one_job(queue_dir: Path, pending_file: Path) -> None:
    running_dir = queue_dir / "running"
    done_dir = queue_dir / "done"
    failed_dir = queue_dir / "failed"
    for d in (running_dir, done_dir, failed_dir):
        d.mkdir(parents=True, exist_ok=True)

    running_file = running_dir / pending_file.name
    try:
        pending_file.replace(running_file)
    except FileNotFoundError:
        return  # Another worker claimed it

    job = json.loads(running_file.read_text(encoding="utf-8"))
    job_id = job["job_id"]
    started = time.time()

    try:
        input_manifest = queue_dir / job["input_manifest_rel"]
        artifact_name = f"{job_id}_metrics.json"
        artifact_path = done_dir / artifact_name

        script_rel = job.get("script_rel", "")
        if script_rel:
            script_path = queue_dir / script_rel
            proc = subprocess.run(
                [sys.executable, str(script_path), "--input", str(input_manifest), "--output", str(artifact_path)],
                capture_output=True,
                text=True,
                timeout=int(job.get("max_runtime_sec", 600)),
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Script exited {proc.returncode}: {proc.stderr[-1000:]}")
            if not artifact_path.exists():
                artifact_path.write_text(
                    json.dumps({"stdout": proc.stdout, "returncode": proc.returncode}, indent=2),
                    encoding="utf-8",
                )
        else:
            # Default built-in smoke benchmark for testing Pro Colab connectivity
            accel = detect_accelerator()
            elapsed = round(time.time() - started, 3)
            result = {
                "job_id": job_id,
                "task_type": job.get("task_type"),
                "accelerator": accel,
                "elapsed_sec": elapsed,
                "completed_at": datetime.now(timezone.utc).isoformat(),
            }
            artifact_path.write_text(json.dumps(result, indent=2, ensure_ascii=False), encoding="utf-8")

        done_meta = {
            "job_id": job_id,
            "status": "done",
            "artifact_filename": artifact_name,
            "elapsed_sec": round(time.time() - started, 3),
            "completed_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp_done = done_dir / f".{job_id}.json.tmp"
        tmp_done.write_text(json.dumps(done_meta, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp_done.replace(done_dir / f"{job_id}.json")
        running_file.unlink(missing_ok=True)
        print(f"[colab-worker] completed {job_id} -> {artifact_name}")

    except Exception as exc:  # noqa: BLE001
        fail_meta = {
            "job_id": job_id,
            "status": "failed",
            "error": f"{exc}\n{traceback.format_exc()[-1500:]}",
            "failed_at": datetime.now(timezone.utc).isoformat(),
        }
        (failed_dir / f"{job_id}.json").write_text(
            json.dumps(fail_meta, indent=2, ensure_ascii=False), encoding="utf-8"
        )
        running_file.unlink(missing_ok=True)
        print(f"[colab-worker] failed {job_id}: {exc}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Google Colab Drive-Queue Worker")
    parser.add_argument("--queue-dir", required=True, help="Synced Drive folder path, e.g. /content/drive/MyDrive/harness_jobs")
    parser.add_argument("--poll-interval", type=float, default=5.0)
    parser.add_argument("--once", action="store_true", help="Process currently pending jobs once and exit")
    args = parser.parse_args()

    queue_dir = Path(args.queue_dir).resolve()
    pending_dir = queue_dir / "pending"
    pending_dir.mkdir(parents=True, exist_ok=True)

    print(f"[colab-worker] watching {pending_dir} ...")
    while True:
        jobs = sorted(p for p in pending_dir.glob("*.json") if not p.name.startswith("."))
        for job_file in jobs:
            process_one_job(queue_dir, job_file)
        if args.once:
            break
        time.sleep(args.poll_interval)


if __name__ == "__main__":
    main()
