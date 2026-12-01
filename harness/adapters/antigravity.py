"""Google Antigravity CLI (agy) Normalized Adapter.

Wraps the local `agy` CLI (or configurable command) as an asynchronous code
execution node. Receives a Blackboard input manifest (containing `plan.md` path)
and writes the agent transcript, git diff, and optional test output to a local
artifact file without streaming raw text back through the outer scheduler.

References:
- Google Antigravity CLI: https://antigravity.google/product/antigravity-cli/
- Google Antigravity MCP Docs: https://antigravity.google/docs/mcp/
"""

from __future__ import annotations

import asyncio
import json
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..protocol import AdapterError, HealthStatus, JobState, JobStatus, ToolAdapter


@dataclass
class _AGYJob:
    job_id: str
    process: asyncio.subprocess.Process
    output_path: Path
    stdout_log: Path
    stderr_log: Path
    repo_dir: Path
    status: JobState = JobState.RUNNING
    error: str = ""


class AntigravityCLIAdapter(ToolAdapter):
    """Adapter for invoking Google Antigravity CLI (`agy`) asynchronously."""

    name = "antigravity"

    def __init__(
        self,
        repo_dir: Path,
        output_dir: Path,
        cli_binary: str = "agy",
        extra_args: list[str] | None = None,
        capture_git_diff: bool = True,
    ) -> None:
        self.repo_dir = Path(repo_dir).resolve()
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.cli_binary = cli_binary
        self.extra_args = extra_args or []
        self.capture_git_diff = capture_git_diff
        self._jobs: dict[str, _AGYJob] = {}

    async def health_check(self) -> HealthStatus:
        resolved = shutil.which(self.cli_binary)
        if not resolved:
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"未在 PATH 中找到 Antigravity CLI 可执行文件 `{self.cli_binary}`。",
                remediation=(
                    "请先安装 Google Antigravity CLI 并确认 `agy --help` 可用，"
                    "或用 --agy-binary / 环境变量 HARNESS_AGY_BINARY / configs/local_config.json 的 cli_binary 指定路径。"
                ),
            )
        if not self.repo_dir.exists():
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"目标代码仓目录不存在: {self.repo_dir}",
                remediation="请检查 --workdir 或 configs/local_config.json 中的 repo_dir。",
            )
        return HealthStatus(adapter_name=self.name, healthy=True, reason=f"cli={resolved}")

    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        params = params or {}
        job_id = f"agy_{uuid.uuid4().hex[:10]}"
        stdout_log = self.output_dir / f"{job_id}.stdout.log"
        stderr_log = self.output_dir / f"{job_id}.stderr.log"
        out_report = self.output_dir / f"{job_id}_report.md"

        # Pass only the input manifest file path to Antigravity so it reads plan.md from disk.
        manifest = json.loads(Path(input_file_path).read_text(encoding="utf-8"))
        instruction = str(manifest.get("instruction") or "").strip()
        prompt_text = (
            instruction
            or f"Task type: {task_type}. Read the execution manifest and referenced artifact paths "
            f"from `{Path(input_file_path).resolve()}` and execute the plan in this workspace."
        )
        args = [*self.extra_args, *params.get("cli_args", [])]
        if "--print" in args:
            # agy treats the token after --print as its value; a following flag
            # would be swallowed as the prompt.  Use --print=<prompt> instead.
            args[args.index("--print")] = f"--print={prompt_text}"
        else:
            args.append(prompt_text)
        cmd = [self.cli_binary, *args]

        stdout_f = stdout_log.open("wb")
        stderr_f = stderr_log.open("wb")
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=str(self.repo_dir),
                stdout=stdout_f,
                stderr=stderr_f,
            )
        except Exception as exc:
            stdout_f.close()
            stderr_f.close()
            raise AdapterError(f"Failed to spawn Antigravity CLI: {exc}") from exc

        # Keep file descriptors closed in parent after fork/spawn on POSIX
        stdout_f.close()
        stderr_f.close()

        self._jobs[job_id] = _AGYJob(
            job_id=job_id,
            process=proc,
            output_path=out_report,
            stdout_log=stdout_log,
            stderr_log=stderr_log,
            repo_dir=self.repo_dir,
        )
        return job_id

    async def _collect_git_diff(self, repo_dir: Path) -> str:
        if not self.capture_git_diff or not (repo_dir / ".git").exists():
            return ""
        proc = await asyncio.create_subprocess_exec(
            "git",
            "diff",
            "--stat",
            cwd=str(repo_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await proc.communicate()
        return out.decode("utf-8", errors="replace").strip()

    async def poll(self, job_id: str) -> JobStatus:
        job = self._jobs.get(job_id)
        if job is None:
            raise AdapterError(f"Unknown Antigravity job_id: {job_id}")

        rc = job.process.returncode
        if rc is None:
            return JobStatus(job_id=job_id, status=JobState.RUNNING, progress=0.5, message="agy running")

        stdout_text = job.stdout_log.read_text(encoding="utf-8", errors="replace") if job.stdout_log.exists() else ""
        stderr_text = job.stderr_log.read_text(encoding="utf-8", errors="replace") if job.stderr_log.exists() else ""

        if rc != 0:
            job.status = JobState.FAILED
            job.error = stderr_text.strip() or f"agy exited with code {rc}"
            return JobStatus(
                job_id=job_id,
                status=JobState.FAILED,
                progress=1.0,
                message=job.error[:400],
            )

        diff_stat = await self._collect_git_diff(job.repo_dir)
        report_lines = [
            f"# Antigravity Execution Report ({job_id})",
            "",
            f"- Repository: `{job.repo_dir}`",
            f"- Exit Code: `{rc}`",
            "",
            "## CLI Output",
            "```text",
            stdout_text.strip() or "(empty stdout)",
            "```",
        ]
        if diff_stat:
            report_lines.extend(["", "## Git Diff Stat", "```text", diff_stat, "```"])

        job.output_path.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
        job.status = JobState.DONE
        return JobStatus(job_id=job_id, status=JobState.DONE, progress=1.0, message="completed")

    async def fetch(self, job_id: str) -> Path:
        job = self._jobs.get(job_id)
        if job is None or job.status != JobState.DONE:
            raise AdapterError(f"Job {job_id} is not completed.")
        return job.output_path

    @staticmethod
    def check_workspace_mcp_config(repo_dir: Path) -> dict[str, Any]:
        """Inspect `.agents/mcp_config.json` in the target Antigravity workspace."""
        cfg_path = Path(repo_dir) / ".agents" / "mcp_config.json"
        if not cfg_path.exists():
            return {"exists": False, "path": str(cfg_path), "servers": []}
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        servers = list(data.get("mcpServers", {}).keys())
        return {"exists": True, "path": str(cfg_path), "servers": servers}
