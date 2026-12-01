"""Gemini web adapter backed by the pure-Python `cooper.py` client.

Why this adapter exists
-----------------------
The original `GeminiWebCDPAdapter` drives the Gemini web DOM through CDP
(Runtime.evaluate + DOM injection).  That works, but it is fragile: a composer
selector change breaks the node, and the answer is scraped from the page.

`cooper.py` already speaks the real wire protocol:
it builds the protobuf request, streams the response, and parses the answer.
It can also continue a conversation by conv id (`--conv c_xxx`).  This adapter
wraps that client behind the harness' normalized contract:

    submit(task_type, input_manifest_path, params) -> job_id
    poll(job_id) -> JobStatus
    fetch(job_id) -> Path

Contract notes
--------------
* Pass-by-reference is preserved: the adapter receives only the input manifest
  path.  It reads the manifest, then *inlines* the referenced artifacts into the
  prompt (cooper.py does not support --attach together with --conv).  Each
  artifact is capped by `max_artifact_chars` so a huge file cannot blow the
  request size.
* The Gemini reply is written to `output_dir/<job_id>.md`; the raw JSON result
  (conv id, elapsed, attempts) is written next to it as `<job_id>.json`.
* Auth failures (HTTP 401/403, expired cookie, CAPTCHA) are surfaced as
  `NEEDS_HUMAN` so the scheduler's circuit breaker pauses instead of retrying.

Conversation reuse (measured 2026-11-29)
---------------------------------------
`cooper.ask(conv=...)` routes through the page: it opens `/app/<hex>`, types,
and replays the captured AID=0 body.  For a conv created by the *pure* path the
page does not find that history and silently starts a NEW conversation, so the
upstream context is lost while the call still "succeeds".  Probe output:

    pure_new   conv=c_1cc2ae3e446cc471 answer=PURE-ONE
    pure_conv  target=c_1cc2ae3e446cc471 returned=c_1cc2ae3e446cc471 same=True
    page_conv  target=c_1cc2ae3e446cc471 returned=c_51f7784ee1b32825 same=False

The pure client *can* continue its own conversations by injecting the conv id
into field 1.8.5.1.72 (`cooper._ask_once(..., conv=...)`).  So this adapter uses
that path by default (`conv_mode="pure"`) and treats a returned conv id that
differs from the target as a failed continuation.  On failure it falls back to
a fresh pure turn with the upstream artifacts inlined, and records the reason in
metadata, so a lost context can never be reported as a successful continuation.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sys
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..protocol import AdapterError, HealthStatus, JobState, JobStatus, ToolAdapter

_DEFAULT_TIMEOUT = 180
_DEFAULT_MAX_ARTIFACT_CHARS = 12000


@dataclass
class _CooperJob:
    job_id: str
    output_path: Path
    json_path: Path
    task: asyncio.Task[None] | None = None
    status: JobState = JobState.RUNNING
    message: str = ""
    conv: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class GeminiCooperAdapter(ToolAdapter):
    """Runs Gemini prompts through the pure-python cooper client."""

    name = "gemini_web"

    def __init__(
        self,
        cooper_py: Path,
        output_dir: Path,
        conv_id: str = "",
        timeout_sec: int = _DEFAULT_TIMEOUT,
        max_artifact_chars: int = _DEFAULT_MAX_ARTIFACT_CHARS,
        cdp_probe_url: str = "http://127.0.0.1:9222/json/version",
        attach_mode: bool = False,
        conv_mode: str = "pure",
        task_mode: bool = True,
    ) -> None:
        self.cooper_py = Path(cooper_py).expanduser().resolve()
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.conv_id = conv_id.strip()
        self.timeout_sec = int(timeout_sec)
        self.max_artifact_chars = int(max_artifact_chars)
        self.cdp_probe_url = cdp_probe_url
        self.attach_mode = bool(attach_mode)
        self.conv_mode = (conv_mode or "pure").strip().lower()
        if self.conv_mode not in ("pure", "page"):
            raise ValueError(f"conv_mode must be 'pure' or 'page', got {conv_mode!r}")
        # Task mode is the default: harness prompts are one-shot work, not a
        # chat.  The page-assisted path makes Gemini itself produce the task
        # request (field 1.8.5.1.50=40, 1.8.5.1.84=1); hand-editing those
        # fields on the chat template is rejected with 403.
        self.task_mode = bool(task_mode)
        self._jobs: dict[str, _CooperJob] = {}
        self._lock = asyncio.Lock()
        self._cooper = None

    # ------------------------------------------------------------------
    # cooper import / health
    # ------------------------------------------------------------------
    def _load_cooper(self):
        if self._cooper is not None:
            return self._cooper
        # Path("") 会解析成当前目录，exists() 为 True；必须确认是文件。
        if not self.cooper_py.is_file():
            raise AdapterError(
                f"cooper.py not found: {self.cooper_py}"
                "（cooper_py 未配置或路径不对，见 --cooper-py / HARNESS_COOPER_PY）"
            )
        folder = str(self.cooper_py.parent)
        if folder not in sys.path:
            sys.path.insert(0, folder)
        import cooper  # type: ignore[import-not-found]

        self._cooper = cooper
        return cooper

    def _cdp_alive(self) -> bool:
        try:
            with urllib.request.urlopen(self.cdp_probe_url, timeout=2.0) as resp:
                return resp.status == 200
        except (urllib.error.URLError, OSError, TimeoutError):
            return False

    async def health_check(self) -> HealthStatus:
        try:
            cooper = await asyncio.to_thread(self._load_cooper)
        except Exception as exc:  # noqa: BLE001
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"cooper.py 无法加载: {exc}",
                remediation="检查 --cooper-py、环境变量 HARNESS_COOPER_PY 或 configs/local_config.json 中的 gemini_web.cooper_py。",
            )

        template = Path(getattr(cooper, "TEMPLATE", ""))
        if not template.exists():
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"cooper 模板不存在: {template}",
                remediation="在 _probe 中重新抓取一次 AID=0 模板（aid0_template.json）。",
            )

        if self.attach_mode and self.conv_id:
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason="cooper.py 不支持 --attach 与 --conv 同时使用。",
                remediation="关闭 attach_mode，或清空 conv_id（改用内联产物模式）。",
            )

        # Both the pure path (cookie jar) and the conv path (page capture) need
        # the user's logged-in Chrome.  A dead CDP port is the most common break.
        if not await asyncio.to_thread(self._cdp_alive):
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason="无法连接本机 Chrome CDP (127.0.0.1:9222)，cooper 取不到 cookie。",
                remediation=(
                    "用已登录 Pro 账号的日常 Chrome 启动调试端口："
                    "chrome.exe --remote-debugging-port=9222，并保持 gemini.google.com 打开。"
                ),
            )

        return HealthStatus(
            adapter_name=self.name,
            healthy=True,
            reason=(
                f"cooper_ok template={template.name} conv={self.conv_id or 'new'} "
                f"conv_mode={self.conv_mode} gemini_mode={'task' if self.task_mode else 'chat'}"
            ),
        )

    # ------------------------------------------------------------------
    # prompt building
    # ------------------------------------------------------------------
    def _resolve_conv(self, manifest: dict[str, Any], params: dict[str, Any]) -> str:
        """Resolve the conversation id for this node.

        Priority:
          1. explicit ``params.conv_id`` (e.g. a deliberately broken id)
          2. ``params.conv_from_dependency``: read the upstream node's
             ``<output_key>__meta`` blackboard artifact and reuse its ``conv``
          3. the adapter-level default ``self.conv_id``
        """
        explicit = str(params.get("conv_id", "") or "").strip()
        if explicit:
            return explicit
        if params.get("conv_from_dependency"):
            for key, info in (manifest.get("input_artifacts") or {}).items():
                if not key.endswith("__meta"):
                    continue
                try:
                    meta = json.loads(
                        Path(str(info.get("path", ""))).read_text(encoding="utf-8")
                    )
                except (OSError, json.JSONDecodeError):
                    continue
                conv = str(meta.get("conv") or "").strip()
                if conv:
                    return conv
        return self.conv_id.strip()

    def _compose_prompt(
        self, manifest: dict[str, Any], continuation: bool = False
    ) -> tuple[str, Path | None]:
        task_type = str(manifest.get("extra", {}).get("task_type", "")) or "task"
        lines = [
            f"[Harness task: {task_type}]",
            str(manifest.get("instruction", "")).strip(),
            "",
            "严格按以上要求直接给出结果，不要复述本提示词。",
        ]

        refs = manifest.get("input_artifacts") or {}
        attach_path: Path | None = None
        if refs:
            lines.append("")
            lines.append("## Upstream artifacts (from the harness blackboard)")
            for key, info in refs.items():
                if key.endswith("__meta"):
                    continue  # adapter handle sidecar, never prompt content
                path = Path(str(info.get("path", "")))
                if not path.exists():
                    lines.append(f"- {key}: MISSING ({path})")
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
                if continuation:
                    # Same Gemini conversation: the previous turn is already in
                    # context, so re-inlining it would only burn tokens.
                    lines.append(
                        f"- {key}: 已在本会话上文提供，直接复用"
                        f"（blackboard: `{path.name}`, sha256={sha}）"
                    )
                    continue
                if self.attach_mode and attach_path is None and not self.conv_id:
                    attach_path = path
                    lines.append(f"- {key}: attached file `{path.name}` (sha256={sha})")
                    lines.append(f"  请读取附件后据此完成任务。")
                    continue
                truncated = len(text) > self.max_artifact_chars
                body = text[: self.max_artifact_chars]
                lines.append(f"\n### {key} ({path.name}, sha256={sha}{', truncated' if truncated else ''})")
                lines.append("```")
                lines.append(body)
                if truncated:
                    lines.append(f"\n... [truncated at {self.max_artifact_chars} chars]")
                lines.append("```")
        return "\n".join(lines), attach_path

    @staticmethod
    def _inlined_chars(manifest: dict[str, Any]) -> int:
        """Characters that would have been inlined but were covered by context."""
        total = 0
        for key, info in (manifest.get("input_artifacts") or {}).items():
            if key.endswith("__meta"):
                continue
            try:
                total += len(Path(str(info.get("path", ""))).read_text(encoding="utf-8"))
            except OSError:
                continue
        return total

    # ------------------------------------------------------------------
    # execution
    # ------------------------------------------------------------------
    @staticmethod
    def _is_auth_failure(exc: BaseException) -> bool:
        text = str(exc).lower()
        return getattr(exc, "status", None) in (401, 403) or any(
            kw in text
            for kw in ("captcha", "cookie", "401", "403", "sign in", "登录", "验证")
        )

    async def _run_job(self, job: _CooperJob, manifest_path: Path, params: dict[str, Any]) -> None:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        conv = self._resolve_conv(manifest, params) or None
        continuation = bool(conv) and bool(params.get("conv_from_dependency"))
        prompt, attach_path = self._compose_prompt(manifest, continuation=continuation)
        timeout = int(params.get("timeout_sec", self.timeout_sec))
        conv_mode = str(params.get("conv_mode") or self.conv_mode).strip().lower()

        fallback_reason = ""
        conv_target = conv or ""
        conv_reused = False
        artifact_chars_saved = 0
        task_mode = bool(params.get("task_mode", self.task_mode))

        async with self._lock:  # one CDP tab / one Gemini turn at a time
            cooper = self._load_cooper()
            t0 = time.time()
            if params.get("page_new") and not conv:
                # Kept for compatibility: create the chat from a real tab.
                result = await asyncio.to_thread(
                    cooper.ask_page_new, prompt, timeout, task_mode=task_mode
                )
                result.setdefault("mode", "page+new")
            elif conv and conv_mode == "pure" and hasattr(cooper, "_ask_once") and not task_mode:
                # Field 1.8.5.1.72 injection, no page.  This is the only path
                # measured to keep the same conv id for a pure-created chat.
                try:
                    result = await asyncio.to_thread(
                        cooper._ask_once, prompt, None, conv, timeout
                    )
                    returned = str(result.get("conv") or "")
                    if returned != conv:
                        raise AdapterError(
                            f"continuation returned a different conv: target={conv} "
                            f"returned={returned or '(none)'}"
                        )
                    conv_reused = True
                    result["mode"] = "pure+conv"
                    result.setdefault("attempts", 1)
                    if continuation:
                        artifact_chars_saved = self._inlined_chars(manifest)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    if self._is_auth_failure(exc):
                        raise
                    fallback_reason = str(exc)[:240]
                    # Context is the one thing we must not silently lose: redo
                    # the turn in a fresh pure chat with artifacts inlined.
                    prompt, attach_path = self._compose_prompt(manifest, continuation=False)
                    result = await asyncio.to_thread(
                        cooper._ask_once, prompt, None, None, timeout
                    )
                    result["mode"] = "pure+inline-fallback"
                    result.setdefault("attempts", 1)
                    conv_reused = False
            else:
                result = await asyncio.to_thread(
                    cooper.ask,
                    prompt,
                    attach_path,
                    conv,
                    timeout,
                    task_mode=task_mode,
                )
                if conv and str(result.get("conv") or "") == conv:
                    conv_reused = True
            elapsed = round(time.time() - t0, 1)

        answer = str(result.get("answer") or "")
        if not answer.strip():
            raise AdapterError("Gemini 返回空答案（cooper ok 但 answer 为空）")

        if task_mode and not result.get("task_mode_captured"):
            raise AdapterError(
                "task_mode=True 但捕获到的请求不是任务模式；"
                f"task_fields={result.get('task_fields')!r}。"
                "拒绝把对话模式的结果当成任务模式返回。"
            )

        if conv and conv_mode == "pure" and not conv_reused and not fallback_reason and not task_mode:
            fallback_reason = (
                f"pure turn did not confirm target conv {conv} "
                f"(returned {result.get('conv') or '(none)'})"
            )

        raw_path = self.output_dir / f"{job.job_id}.raw.md"
        raw_bytes = answer.encode("utf-8")
        # Write bytes, not text mode: text mode would turn every "\n" into
        # "\r\n" on Windows and silently change Gemini's answer.
        raw_path.write_bytes(raw_bytes)
        answer_sha = hashlib.sha256(raw_bytes).hexdigest()

        job.conv = str(result.get("conv") or conv or "")
        job.metadata = {
            "conv": job.conv,
            "mode": result.get("mode"),
            "task_mode": task_mode,
            "task_fields": result.get("task_fields"),
            "attempts": result.get("attempts"),
            "elapsed_sec": elapsed,
            "frames": result.get("frames"),
            "bytes": result.get("bytes"),
            "attach": result.get("attach"),
            "conv_target": conv_target,
            "conv_reused": conv_reused,
            "conv_mode": conv_mode,
            "inline_fallback": bool(fallback_reason),
            "fallback_reason": fallback_reason,
            "artifact_chars_saved": artifact_chars_saved,
            "raw_answer_path": str(raw_path),
            "raw_answer_sha256": answer_sha,
            "raw_answer_chars": len(answer),
        }

        header = [
            f"# Gemini (cooper.py) Output - {job.job_id}",
            "",
            f"- conv: `{job.conv or '(new)'}`",
            f"- mode: `{result.get('mode')}`",
            f"- task_mode: `{task_mode}` fields={result.get('task_fields')}",
            f"- conv_target: `{conv_target or '(new)'}` / reused={conv_reused}",
            f"- elapsed: {elapsed}s / attempts={result.get('attempts')}",
            f"- prompt_sha256: `{hashlib.sha256(prompt.encode()).hexdigest()}`",
            f"- raw_answer: `{raw_path}`",
        ]
        if fallback_reason:
            header.append(f"- inline_fallback: {fallback_reason}")
        header += ["", "---", ""]
        job.output_path.write_text("\n".join(header) + answer + "\n", encoding="utf-8")
        job.json_path.write_text(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "conv": job.conv,
                    "elapsed_sec": elapsed,
                    "metadata": job.metadata,
                    "prompt_chars": len(prompt),
                    "answer_chars": len(answer),
                    "answer_sha256": answer_sha,
                    "raw_answer_path": str(raw_path),
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        with (self.output_dir / "conv_log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"job_id": job.job_id, "conv": job.conv, "ts": time.time()}) + "\n")
        job.status = JobState.DONE
        job.message = "completed"

    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        params = params or {}
        job_id = f"{self.name}_{uuid.uuid4().hex[:10]}"
        job = _CooperJob(
            job_id=job_id,
            output_path=self.output_dir / f"{job_id}.md",
            json_path=self.output_dir / f"{job_id}.json",
        )
        self._jobs[job_id] = job
        job.task = asyncio.create_task(self._run_job(job, Path(input_file_path), params))
        return job_id

    async def poll(self, job_id: str) -> JobStatus:
        job = self._jobs.get(job_id)
        if job is None:
            raise AdapterError(f"Unknown cooper job_id: {job_id}")

        if job.task is not None and not job.task.done():
            return JobStatus(job_id=job_id, status=JobState.RUNNING, progress=0.5, message="gemini turn running")

        exc = job.task.exception() if job.task else None
        if exc is not None:
            text = str(exc)
            status_code = getattr(exc, "status", None)
            auth_failure = status_code in (401, 403) or any(
                kw in text.lower()
                for kw in ("captcha", "cookie", "401", "403", "sign in", "登录", "验证")
            )
            if auth_failure:
                job.status = JobState.NEEDS_HUMAN
                return JobStatus(
                    job_id=job_id,
                    status=JobState.NEEDS_HUMAN,
                    progress=0.0,
                    message=text,
                    metadata={
                        "remediation": "在已登录的 Chrome 里完成验证/重新登录，然后 --resume。",
                        "conv": job.conv,
                    },
                )
            job.status = JobState.FAILED
            return JobStatus(job_id=job_id, status=JobState.FAILED, progress=1.0, message=text)

        return JobStatus(
            job_id=job_id,
            status=JobState.DONE,
            progress=1.0,
            message="completed",
            metadata=dict(job.metadata),
        )

    async def fetch(self, job_id: str) -> Path:
        job = self._jobs.get(job_id)
        if job is None or job.status != JobState.DONE:
            raise AdapterError(f"cooper job {job_id} is not completed.")
        return job.output_path
