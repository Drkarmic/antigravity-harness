"""Task router: turn one user sentence into a strict online/offline assignment.

This module is deliberately transport-agnostic.  `Router` builds the prompt that
is sent to Gemini through the existing `GeminiCooperAdapter`, and parses whatever
Gemini returns with layered JSON recovery:

  1. whole answer as JSON
  2. fenced ```json blocks
  3. the first balanced {...} object found in prose
  4. small repairs (trailing commas, // comments, Python-style literals)

If every layer fails, `RoutePlanParseError` carries the raw answer so the
orchestrator can ask Gemini for exactly one repair round instead of guessing.
"""

from __future__ import annotations

import ast
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

ONLINE_NOTEBOOKLM = "notebooklm"
ONLINE_GEMINI = "gemini"

_NOTEBOOKLM_ALIASES = {
    "notebooklm",
    "notebook_lm",
    "notebook-lm",
    "nlm",
    "notebook",
    "research",
}
_GEMINI_ALIASES = {
    "gemini",
    "gemini_web",
    "gemini-web",
    "web",
    "reasoning",
    "summarize",
    "summary",
    "writing",
}

_PLAN_KEYS = ("plan", "task_plan", "route", "route_plan", "assignment", "result")


class RoutePlanParseError(ValueError):
    """Gemini did not return a usable route plan."""

    def __init__(self, message: str, raw: str, attempts: list[str] | None = None) -> None:
        self.raw = raw
        self.attempts = attempts or []
        super().__init__(message)


@dataclass
class OnlineTask:
    id: str
    kind: str
    instruction: str
    depends_on: list[str] = field(default_factory=list)


@dataclass
class OfflineTask:
    id: str
    instruction: str
    cwd: str
    acceptance: str
    depends_on: list[str] = field(default_factory=list)
    why_offline: str = ""


@dataclass
class RoutePlan:
    request: str
    rationale: str
    online: list[OnlineTask]
    offline: list[OfflineTask]
    diagnostics: list[str] = field(default_factory=list)
    raw_chars: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "request": self.request,
            "rationale": self.rationale,
            "online": [t.__dict__ for t in self.online],
            "offline": [t.__dict__ for t in self.offline],
            "diagnostics": self.diagnostics,
            "raw_chars": self.raw_chars,
        }


def _strip_noise(text: str) -> str:
    return (
        text.replace("\ufeff", "")
        .replace("\u200b", "")
        .replace("\u200c", "")
        .replace("\u200d", "")
        .replace("\xa0", " ")
    )


def _balanced_objects(text: str) -> Iterable[str]:
    """Yield top-level {...} spans, ignoring braces inside JSON strings."""
    i = 0
    n = len(text)
    while i < n:
        if text[i] != "{":
            i += 1
            continue
        depth = 0
        in_str = False
        escaped = False
        j = i
        while j < n:
            ch = text[j]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        yield text[i : j + 1]
                        break
            j += 1
        i = j + 1 if depth == 0 else i + 1


def _repair_json(text: str) -> str:
    s = _strip_noise(text).strip()
    # Strip prose before the first brace / after the last brace.
    first, last = s.find("{"), s.rfind("}")
    if first > 0 and last > first:
        s = s[first : last + 1]
    s = re.sub(r"/\*.*?\*/", "", s, flags=re.DOTALL)
    s = re.sub(r"(?m)^\s*//.*$", "", s)
    s = re.sub(r",(\s*[}\]])", r"\1", s)
    return s.strip()


def _load_candidate(candidate: str) -> tuple[Any, str]:
    text = _strip_noise(candidate).strip()
    if not text:
        raise ValueError("empty candidate")
    try:
        return json.loads(text), "json.loads"
    except json.JSONDecodeError:
        pass
    repaired = _repair_json(text)
    try:
        return json.loads(repaired), "json.loads(repaired)"
    except json.JSONDecodeError:
        pass
    try:
        # Single quotes / Python True/False/None.
        return ast.literal_eval(repaired), "ast.literal_eval(repaired)"
    except (ValueError, SyntaxError) as exc:
        raise ValueError(f"not parseable: {exc}") from exc


def _candidates(raw: str) -> Iterable[tuple[int, str, str]]:
    """Yield (priority, candidate_text, label) in confidence order."""
    text = _strip_noise(raw).strip()
    yield 0, text, "whole_answer"

    fenced = re.findall(r"```(?:json|JSON)?\s*(.*?)```", text, flags=re.DOTALL)
    for idx, block in enumerate(fenced, 1):
        yield 1, block.strip(), f"fenced_block_{idx}"
        for obj in _balanced_objects(block):
            yield 2, obj, f"fenced_block_{idx}_object"

    for idx, obj in enumerate(_balanced_objects(text), 1):
        yield 3, obj, f"prose_object_{idx}"

    first, last = text.find("{"), text.rfind("}")
    if first >= 0 and last > first:
        yield 4, text[first : last + 1], "brace_slice"


def _unwrap_plan(data: Any) -> tuple[Any, str]:
    if not isinstance(data, dict):
        return data, ""
    for key in _PLAN_KEYS:
        value = data.get(key)
        if isinstance(value, dict) and ("online" in value or "offline" in value):
            return value, f"unwrapped `{key}`"
    return data, ""


def _normalize_kind(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in _NOTEBOOKLM_ALIASES:
        return ONLINE_NOTEBOOKLM
    if text in _GEMINI_ALIASES:
        return ONLINE_GEMINI
    return ONLINE_GEMINI


def _safe_id(value: Any, fallback: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_-]+", "_", str(value or "").strip()).strip("_")
    return text or fallback


def _unique_id(candidate: str, used: set[str]) -> str:
    base = candidate
    n = 2
    while candidate in used:
        candidate = f"{base}_{n}"
        n += 1
    used.add(candidate)
    return candidate


def _resolve_cwd(value: Any, default_cwd: Path, allowed_root: Path) -> Path:
    text = str(value or "").strip()
    if not text:
        text = str(default_cwd)
    text = os.path.expandvars(os.path.expanduser(text))
    cwd = Path(text)
    if not cwd.is_absolute():
        cwd = default_cwd / cwd
    cwd = cwd.resolve()
    root = allowed_root.resolve()
    if cwd != root and root not in cwd.parents:
        raise RoutePlanParseError(
            f"offline cwd escapes the allowed workspace: {cwd} (allowed root: {root})",
            raw="",
        )
    return cwd


def parse_route_plan(
    raw: str,
    request: str,
    default_cwd: Path,
    allowed_root: Path | None = None,
) -> RoutePlan:
    """Parse and validate a Gemini route plan, trying several recovery layers."""
    default_cwd = Path(default_cwd).resolve()
    allowed_root = Path(allowed_root or default_cwd).resolve()
    diagnostics: list[str] = []
    attempts: list[str] = []
    parsed: Any = None
    used_label = ""

    for priority, candidate, label in _candidates(raw):
        attempts.append(label)
        try:
            data, how = _load_candidate(candidate)
        except ValueError:
            continue
        data, unwrap_note = _unwrap_plan(data)
        if not isinstance(data, dict):
            continue
        if not any(k in data for k in ("online", "offline")):
            continue
        parsed = data
        used_label = f"{label} -> {how}"
        if priority > 0:
            diagnostics.append(f"JSON 不在答案开头/整体，使用 {used_label} 提取")
        elif how != "json.loads":
            diagnostics.append(f"整段答案经过修复后才可解析（{how}）")
        if unwrap_note:
            diagnostics.append(unwrap_note)
        break

    if parsed is None:
        raise RoutePlanParseError(
            "Gemini 输出中找不到包含 online/offline 的 JSON 对象；已尝试："
            + ", ".join(dict.fromkeys(attempts)),
            raw=raw,
            attempts=list(dict.fromkeys(attempts)),
        )

    online_raw = parsed.get("online", [])
    offline_raw = parsed.get("offline", [])
    if online_raw is None:
        online_raw = []
    if offline_raw is None:
        offline_raw = []
    if not isinstance(online_raw, list) or not isinstance(offline_raw, list):
        raise RoutePlanParseError("`online` 与 `offline` 必须是数组", raw=raw, attempts=attempts)
    if not online_raw and not offline_raw:
        raise RoutePlanParseError("`online` 与 `offline` 同时为空，无法执行", raw=raw, attempts=attempts)

    used: set[str] = set()
    online: list[OnlineTask] = []
    for index, item in enumerate(online_raw, 1):
        if isinstance(item, str):
            diagnostics.append(f"online[{index}] 是字符串，已补默认 kind=gemini")
            item = {"instruction": item}
        if not isinstance(item, dict):
            raise RoutePlanParseError(f"online[{index}] 不是对象: {item!r}", raw=raw, attempts=attempts)
        instruction = str(item.get("instruction") or item.get("task") or "").strip()
        if not instruction:
            raise RoutePlanParseError(f"online[{index}] 缺少 instruction", raw=raw, attempts=attempts)
        task_id = _unique_id(_safe_id(item.get("id"), f"online_{index}"), used)
        online.append(
            OnlineTask(
                id=task_id,
                kind=_normalize_kind(item.get("kind") or item.get("tool")),
                instruction=instruction,
                depends_on=[str(x) for x in (item.get("depends_on") or [])],
            )
        )

    offline: list[OfflineTask] = []
    for index, item in enumerate(offline_raw, 1):
        if isinstance(item, str):
            diagnostics.append(
                f"offline[{index}] 是字符串，已补 cwd={default_cwd} 和默认验收标准"
            )
            item = {"instruction": item}
        if not isinstance(item, dict):
            raise RoutePlanParseError(f"offline[{index}] 不是对象: {item!r}", raw=raw, attempts=attempts)
        instruction = str(item.get("instruction") or item.get("task") or "").strip()
        if not instruction:
            raise RoutePlanParseError(f"offline[{index}] 缺少 instruction", raw=raw, attempts=attempts)
        try:
            cwd = _resolve_cwd(item.get("cwd"), default_cwd, allowed_root)
        except RoutePlanParseError as exc:
            raise RoutePlanParseError(f"offline[{index}] {exc}", raw=raw, attempts=attempts) from exc
        acceptance = str(
            item.get("acceptance")
            or item.get("acceptance_criteria")
            or item.get("verify")
            or ""
        ).strip()
        if not acceptance:
            acceptance = "命令退出码为 0，且任务描述中要求的文件/输出存在。"
            diagnostics.append(f"offline[{index}] 缺少 acceptance，已补默认验收标准")
        original_cwd = str(item.get("cwd") or "").strip()
        if original_cwd and original_cwd != str(cwd):
            diagnostics.append(f"offline[{index}] cwd {original_cwd!r} -> {cwd}")
        task_id = _unique_id(_safe_id(item.get("id"), f"offline_{index}"), used)
        why_offline = str(
            item.get("why_offline") or item.get("offline_reason") or ""
        ).strip()
        if not why_offline:
            diagnostics.append(
                f"offline[{index}] 缺少 why_offline（未声明本地副作用类别），保留但需人工复核"
            )
        offline.append(
            OfflineTask(
                id=task_id,
                instruction=instruction,
                cwd=str(cwd),
                acceptance=acceptance,
                depends_on=[str(x) for x in (item.get("depends_on") or [])],
                why_offline=why_offline,
            )
        )

    rationale = str(parsed.get("summary") or parsed.get("rationale") or "").strip()
    if not rationale:
        diagnostics.append("缺少 summary/rationale，已留空")

    return RoutePlan(
        request=request,
        rationale=rationale,
        online=online,
        offline=offline,
        diagnostics=diagnostics,
        raw_chars=len(raw),
    )


class Router:
    """Builds the planning prompt and validates Gemini's answer."""

    def __init__(
        self,
        default_cwd: Path,
        allowed_root: Path | None = None,
        online_tools: tuple[str, ...] = (ONLINE_GEMINI, ONLINE_NOTEBOOKLM),
        offline_tool: str = "Antigravity (agy CLI)",
    ) -> None:
        self.default_cwd = Path(default_cwd).resolve()
        self.allowed_root = Path(allowed_root or default_cwd).resolve()
        self.online_tools = online_tools
        self.offline_tool = offline_tool

    def build_prompt(self, request: str) -> str:
        tools = "、".join(self.online_tools)
        return f"""你是主 agent（Gemini）。用户只输入一句话，你要把它拆成 online 与 offline 两类子任务。

## 硬性路由策略：网页端 Gemini 优先（最高优先级，覆盖其他一切考虑）
- **默认把全部工作保留在 online，由你（网页端 Gemini）完成。** 不要为了"分工"或"凑数"拆出 offline。
- 只有当任务确实需要下面四类**本地副作用**之一时，才允许把该步骤放进 offline，交给 {self.offline_tool}：
  1. **部署到本地**：启动/停止本地服务、写本地部署目录、安装本地依赖、配置本地运行环境；
  2. **修改/创建/删除本地文件**：代码、配置、文档、数据文件都算；
  3. **在本地运行测试**：pytest / npm test / 构建验证等必须在本机执行并读取结果；
  4. **在本地执行命令**：shell / PowerShell / CLI，必须在本机产生实际输出或副作用。
- 判断标准只有一条：**只有"必须在本机产生副作用"才 offline。** 只是给方案、给代码、给命令、给步骤、做审查、做解释、做总结、查资料——即使内容涉及文件、测试、部署，也必须留在 online。
- **正例（必须留在 online）**：
  - "给我一个 hello.py 的实现和运行命令" → 只给代码和命令，不落地 → 全部 online。
  - "审查这段代码 / 解释这个报错 / 给出部署步骤" → 只分析、不执行 → 全部 online。
  - "帮我查一下 pytest 怎么配置，然后告诉我改哪几行" → 查资料 + 给改法 → 全部 online。
  - "写一份上线检查清单" → 纯写作 → 全部 online。
- **反例（不要这样拆）**：
  - 把"给出代码"放 online、把"运行代码"放 offline，但用户并没有要求真的运行 → 这是过度拆分，必须合并回 online。
  - 只因为任务里出现"文件 / 测试 / 部署"这些词就拆 offline → 错误；要出现**真实的本地动作**才算。
  - 把同一件事拆成"online 给建议 + offline 再执行" → 禁止重复；能线上完成的不要线下重复。
- 每个 offline 任务都必须在 `why_offline` 字段写明触发的是上面第 1/2/3/4 类中的哪一类，并简述本地副作用；写不出类别就**不许**放进 offline。
- 如果 offline 为空，`summary` 必须明确写"无需本地落地，全部在 online 完成"。
- 只有落到 offline 的步骤才需要写 `cwd` 和 `acceptance`；offline 必须是**可直接执行**的指令，不能写"优化一下"这种空话，且会按数组顺序串行执行。
- online 任务包括：推理、写作、解释、总结、代码/方案/命令的生成，以及调用 NotebookLM 查资料（kind=notebooklm）。

## 可用在线工具
{tools}

## 工作区
cwd 必须是 `{self.default_cwd}` 或其子目录；相对路径按 cwd 解析。

## 输出格式（严格 JSON，不要 markdown 围栏，不要解释，不要前后缀）
{{
  "summary": "一句话说明你的路由判断理由",
  "online": [
    {{"id": "o1", "kind": "gemini", "instruction": "线上任务的具体指令"}},
    {{"id": "o2", "kind": "notebooklm", "instruction": "要查的资料问题"}}
  ],
  "offline": [
    {{
      "id": "f1",
      "instruction": "具体做什么：创建哪个文件/改哪个函数/运行哪条命令",
      "cwd": "{self.default_cwd}",
      "acceptance": "可机器检查的验收标准：文件存在、命令退出码 0、输出包含什么",
      "why_offline": "类别 2：需要在本机创建/修改文件"
    }}
  ]
}}

注意：绝大多数请求应输出 `"offline": []`。只有出现真实本地副作用时才填写 offline。

## 用户请求
{request}
"""

    def build_repair_prompt(self, request: str, raw: str, error: str) -> str:
        return f"""你上一次被要求输出路由 JSON，但输出无法解析。

## 解析错误
{error}

## 你上次的原始输出（截断）
```text
{raw[:6000]}
```

## 重新输出
只输出一个合法 JSON 对象，结构必须是：
{{"summary": "...", "online": [{{"id":"o1","kind":"gemini","instruction":"..."}}], "offline": [{{"id":"f1","instruction":"...","cwd":"{self.default_cwd}","acceptance":"...","why_offline":"类别 1/2/3/4 + 本地副作用"}}]}}
不要 markdown 围栏，不要解释，不要注释，不要尾随逗号。cwd 必须是 `{self.default_cwd}` 或其子目录。
硬性策略仍然有效：默认全部 online；只有真的需要部署到本地 / 修改本地文件 / 本地跑测试 / 本地执行命令时才给 offline，且必须写 why_offline。

## 用户请求
{request}
"""

    def parse(self, raw: str, request: str) -> RoutePlan:
        return parse_route_plan(
            raw,
            request=request,
            default_cwd=self.default_cwd,
            allowed_root=self.allowed_root,
        )
