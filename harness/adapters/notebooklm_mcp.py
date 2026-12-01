"""NotebookLM (Gemini Notebook) MCP Bridge Adapter.

Connects to a local stdio MCP server (such as `alfredang/notebooklm-mcp`:
https://github.com/alfredang/notebooklm-mcp) via JSON-RPC 2.0 over stdin/stdout,
enforcing the "dump large text to disk, return path only" pattern.

Includes a session-cookie health check so expired Chrome cookies immediately
surface `NEEDS_HUMAN` to trigger the Harness circuit breaker instead of looping.

Google AI Pro note:
- Gemini Notebook under Google AI Pro supports up to 300 sources per notebook
  and higher limits for Q&A and Reports.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..protocol import AdapterError, HealthStatus, JobState, JobStatus, ToolAdapter

_REF_TITLE_KEYS = ("title", "source_title", "name", "display_name")


def _unwrap_nlm_payload(raw_text: str) -> dict[str, Any] | None:
    """Return `{"answer": ..., "references": [...]}` if `raw_text` is that JSON.

    NotebookLM's MCP server returns the answer as a JSON *string*; the adapter
    must unwrap it instead of dumping escaped JSON into the artifact.
    """
    text = raw_text.strip()
    if not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            return None
    if isinstance(payload, dict) and "answer" in payload:
        return payload
    return None


def _reference_title(ref: Any, index: int) -> str:
    if isinstance(ref, dict):
        for key in _REF_TITLE_KEYS:
            value = ref.get(key)
            if value:
                return str(value).strip()
        source_id = str(ref.get("source_id", "")).strip()
        if source_id:
            return f"来源 `{source_id}`"
        return f"参考来源 {index}"
    text = str(ref).strip()
    return text or f"参考来源 {index}"


def _compact_numbers(numbers: list[str]) -> str:
    """Render citation numbers compactly: `#1–#5` when contiguous, else `#1, #3`."""
    try:
        values = sorted({int(n) for n in numbers})
    except (TypeError, ValueError):
        return ", ".join(f"#{n}" for n in numbers)
    if not values:
        return "-"
    if len(values) > 1 and values[-1] - values[0] == len(values) - 1:
        return f"#{values[0]}–#{values[-1]}"
    return ", ".join(f"#{n}" for n in values)


def _format_research_markdown(
    raw_text: str, job_id: str, tool_name: str, notebook_id: str
) -> str:
    """Render the MCP payload as clean Markdown: answer body + compact refs."""
    payload = _unwrap_nlm_payload(raw_text)
    references: list[Any] = []
    if payload is None:
        body = raw_text.strip()
    else:
        body = str(payload.get("answer") or "").strip()
        raw_refs = payload.get("references") or []
        references = raw_refs if isinstance(raw_refs, list) else []
        if not body:
            body = "（NotebookLM 返回空答案。）"

    lines = [
        f"# NotebookLM Research Artifact ({job_id})",
        "",
        f"- Tool: `{tool_name}`",
        f"- Notebook ID: `{notebook_id}`",
        f"- References: {len(references)}",
        "",
        "---",
        "",
        body,
        "",
    ]
    if references:
        lines += ["## 参考来源", ""]
        # Group repeated citations of the same source so 62 citation markers do
        # not turn into 62 identical lines; each distinct source is one line.
        groups: dict[tuple[str, str], list[str]] = {}
        for index, ref in enumerate(references, 1):
            number = ref.get("citation_number", index) if isinstance(ref, dict) else index
            source_id = str(ref.get("source_id", "")).strip() if isinstance(ref, dict) else ""
            title = _reference_title(ref, index)
            groups.setdefault((title, source_id), []).append(str(number))
        suffix = f"，{len(groups)} 个来源" if len(groups) != len(references) else ""
        lines += [f"共 {len(references)} 条引用{suffix}（同一来源已合并）。", ""]
        for index, ((title, _source_id), numbers) in enumerate(groups.items(), 1):
            lines.append(f"{index}. {title} — 引用 {_compact_numbers(numbers)}")
        lines.append("")
    return "\n".join(lines)


@dataclass
class _MCPJob:
    job_id: str
    task: asyncio.Task[Path]
    output_path: Path
    status: JobState = JobState.RUNNING
    error: str = ""
    needs_human: bool = False
    remediation: str = ""


class NotebookLMMCPAdapter(ToolAdapter):
    """Stdio JSON-RPC 2.0 client for open-source NotebookLM MCP servers."""

    name = "notebooklm_mcp"

    def __init__(
        self,
        server_command: list[str] | str,
        output_dir: Path,
        cookie_storage_path: Path | None = None,
        default_notebook_id: str = "",
        tool_name: str = "ask_notebook",
        max_sources_hint: int = 300,
    ) -> None:
        self.server_command = (
            shlex.split(server_command) if isinstance(server_command, str) else list(server_command)
        )
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.cookie_storage_path = Path(cookie_storage_path).expanduser() if cookie_storage_path else None
        self.default_notebook_id = default_notebook_id
        self.tool_name = tool_name
        self.max_sources_hint = max_sources_hint
        self._jobs: dict[str, _MCPJob] = {}

    async def health_check(self) -> HealthStatus:
        if not self.server_command:
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason="未配置 NotebookLM MCP Server 启动命令。",
                remediation="请在 configs/local_config.json 中设置 notebooklm_mcp.server_command。",
            )
        if self.cookie_storage_path is not None and not self.cookie_storage_path.exists():
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"NotebookLM 登录态 Cookie 文件不存在: {self.cookie_storage_path}",
                remediation="请运行 `uv run notebooklm login` 刷新浏览器登录态后恢复任务。",
            )
        return HealthStatus(adapter_name=self.name, healthy=True)

    async def _call_mcp_tool(self, tool_name: str, arguments: dict[str, Any]) -> str:
        """Invoke a single MCP tool call over stdio JSON-RPC 2.0.

        stdin must stay open until the tool responds: closing it (as
        communicate(payload) does) makes FastMCP tear down its write stream and
        the response is lost with ClosedResourceError.
        """
        proc = await asyncio.create_subprocess_exec(
            *self.server_command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None

        stderr_chunks: list[bytes] = []

        async def _drain_stderr() -> None:
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    return
                stderr_chunks.append(chunk)

        err_task = asyncio.create_task(_drain_stderr())

        async def _send(payload: dict[str, Any]) -> None:
            proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
            await proc.stdin.drain()

        async def _read_id(want_id: int, timeout: float) -> dict[str, Any]:
            while True:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout)
                if not line:
                    raise AdapterError(
                        "NotebookLM MCP closed stdout before responding. stderr="
                        + b"".join(stderr_chunks).decode("utf-8", "replace")[-400:]
                    )
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if msg.get("id") == want_id:
                    return msg

        try:
            await _send(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "normalized-harness-pro", "version": "0.1.0"},
                    },
                }
            )
            await _read_id(1, 60)
            await _send({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            await _send(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": tool_name, "arguments": arguments},
                }
            )
            msg = await _read_id(2, 240)
        finally:
            try:
                proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            if proc.returncode is None:
                proc.terminate()
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except asyncio.TimeoutError:
                proc.kill()
            await err_task

        if "error" in msg:
            err_msg = str(msg["error"])
            if any(tok in err_msg.lower() for tok in ("cookie", "auth", "401", "login", "expired")):
                raise PermissionError(err_msg)
            raise AdapterError(f"MCP error: {err_msg}")
        result = msg.get("result", {})
        content_blocks = result.get("content", [])
        texts = [b.get("text", "") for b in content_blocks if isinstance(b, dict)]
        return "\n\n".join(t for t in texts if t) or json.dumps(result, ensure_ascii=False, indent=2)

    async def _run_job(
        self,
        job_id: str,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any],
        output_path: Path,
    ) -> Path:
        manifest = json.loads(Path(input_file_path).read_text(encoding="utf-8"))
        tool_name = params.get("mcp_tool", self.tool_name)
        # server.py: ask_notebook(notebook_id: str, question: str) -- exact names.
        arguments = {
            "notebook_id": params.get("notebook_id", self.default_notebook_id),
            "question": manifest.get("instruction", ""),
            **params.get("tool_args", {}),
        }
        raw_text = await self._call_mcp_tool(tool_name, arguments)

        # Core engineering rule: dump full retrieved research directly to local disk
        # so the outer Harness / Antigravity only ever passes the file path.
        # MCP returns {"answer": ..., "references": [...]}; render it as Markdown
        # (answer as body, one compact line per reference) instead of raw JSON.
        output_path.write_text(
            _format_research_markdown(
                raw_text, job_id, tool_name, str(arguments.get("notebook_id", ""))
            ),
            encoding="utf-8",
        )
        return output_path

    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        params = params or {}
        job_id = f"nlm_{uuid.uuid4().hex[:10]}"
        out_path = self.output_dir / f"{job_id}_research.md"
        task = asyncio.create_task(self._run_job(job_id, task_type, input_file_path, params, out_path))
        self._jobs[job_id] = _MCPJob(job_id=job_id, task=task, output_path=out_path)
        return job_id

    async def poll(self, job_id: str) -> JobStatus:
        job = self._jobs.get(job_id)
        if job is None:
            raise AdapterError(f"Unknown NotebookLM job_id: {job_id}")

        if not job.task.done():
            return JobStatus(job_id=job_id, status=JobState.RUNNING, progress=0.5, message="MCP call in flight")

        exc = job.task.exception()
        if exc is not None:
            if isinstance(exc, PermissionError):
                job.status = JobState.NEEDS_HUMAN
                job.needs_human = True
                job.remediation = "NotebookLM Cookie 已失效，请重新运行 `uv run notebooklm login` 刷新登录态。"
                return JobStatus(
                    job_id=job_id,
                    status=JobState.NEEDS_HUMAN,
                    progress=0.0,
                    message=str(exc),
                    metadata={"remediation": job.remediation},
                )
            job.status = JobState.FAILED
            job.error = str(exc)
            return JobStatus(job_id=job_id, status=JobState.FAILED, progress=1.0, message=str(exc))

        job.status = JobState.DONE
        return JobStatus(job_id=job_id, status=JobState.DONE, progress=1.0, message="saved to disk")

    async def fetch(self, job_id: str) -> Path:
        job = self._jobs.get(job_id)
        if job is None or job.status != JobState.DONE:
            raise AdapterError(f"Job {job_id} is not completed.")
        return job.output_path
