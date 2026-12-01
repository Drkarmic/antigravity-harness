"""用量查询：默认走 Antigravity 本地凭据（零 token），旧 Chrome CDP 仅保留为可选源。

默认 ``python -m harness.usage`` 调用 :mod:`harness.antigravity_usage`：从
Windows 凭据管理器读取 Antigravity 的本地 OAuth 凭据，直连
``v1internal:retrieveUserQuotaSummary``，不发送任何模型对话请求。下面的
Chrome CDP 代码仍可用 ``--source gemini`` / ``--source all`` 调用。

为什么旧实现走 CDP 抓页面而不是抓内部 API：
* Gemini 网页端的 ``/usage`` 是登录态页面，额度数据由 Google 前端脚本渲染；
  直接抓 GraphQL/batchexecute 需要复刻查询签名与鉴权，实测 RPC 返回里没有
  可读的百分比字段（详见 ``QUOTA_REPORT.md`` 与 ``USAGE_REPORT.md``）。
* 用户当前 Chrome 已带 ``--remote-debugging-port=9222`` 并登录 Pro 账号，
  打开/复用 ``/usage`` 标签页、读 DOM 文本最稳，也不需要重新登录。

实测（2026-11-29）页面能抓到：
    用量限额 / PRO / 刚刚更新
    当前用量  已使用 25%  重置时间：9:23
    每周限额  重置时间：12月2日7:23  已使用 24%

抓不到的：具体模型名、绝对用量上限。页面本身只渲染百分比，没有
``已用/上限`` 的绝对数字，因此输出里如实标注而不是编造。

NotebookLM（现重定向到 notebook.google.com 的 Gemini Notebook）在“设置”→“用量”
里有独立的“Gemini Notebook AI 用量和限额”弹窗，同样能抓到百分比和重置时间。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

try:  # 正常以 ``python -m harness.usage`` 运行
    from .antigravity_usage import collect_antigravity_usage
except ImportError:  # 直接执行 harness/usage.py 时
    from antigravity_usage import collect_antigravity_usage  # type: ignore[no-redef]

DEFAULT_CDP_URL = "http://127.0.0.1:9222"
GEMINI_USAGE_URL = "https://gemini.google.com/usage"
NOTEBOOKLM_URL = "https://notebooklm.google.com/"
NOTEBOOK_HOSTS = ("notebook.google.com", "notebooklm.google.com")

_PERCENT_RE = re.compile(
    r"(?:已使用|used)\s*([0-9]+(?:\.[0-9]+)?)\s*[%％]"
    r"|([0-9]+(?:\.[0-9]+)?)\s*[%％]\s*(?:已使用|used)",
    re.IGNORECASE,
)
_RESET_RE = re.compile(
    r"(?:重置时间|重设时间|resets?(?:\s+(?:at|on))?)\s*[：:]\s*([^\n\r]+)",
    re.IGNORECASE,
)
_UPDATED_RE = re.compile(
    r"(刚刚更新|[0-9]+\s*(?:秒|分钟|小时|天)前更新|更新于[^\n\r]*|Updated[^\n\r]*)",
    re.IGNORECASE,
)
_PLAN_RE = re.compile(
    r"(?:用量限额|Usage limits)\s*\n?\s*(PRO|Pro|ULTRA|Ultra|FREE|Free|免费版|基础版|AI Ultra)",
    re.IGNORECASE,
)


class UsageError(RuntimeError):
    """用量抓取失败；消息里带具体卡点。"""


@dataclass
class UsagePeriod:
    label: str
    used_percent: float
    reset: str
    window: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "used_percent": self.used_percent,
            "reset": self.reset,
            "window": self.window,
        }


@dataclass
class GeminiUsage:
    plan: str
    updated: str
    periods: list[UsagePeriod]
    url: str
    captured_at: str
    raw_text: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan": self.plan,
            "updated": self.updated,
            "periods": [p.to_dict() for p in self.periods],
            "url": self.url,
            "captured_at": self.captured_at,
            "notes": self.notes,
        }


@dataclass
class NotebookLMUsage:
    title: str
    periods: list[UsagePeriod]
    url: str
    captured_at: str
    raw_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "periods": [p.to_dict() for p in self.periods],
            "url": self.url,
            "captured_at": self.captured_at,
        }


# ----------------------------------------------------------------------
# CDP plumbing
# ----------------------------------------------------------------------
def _http_json(url: str, method: str = "GET", timeout: float = 5.0) -> Any:
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8", errors="replace")
    return json.loads(body) if body else None


class CDPError(RuntimeError):
    pass


class CDPClient:
    """Minimal Chrome DevTools Protocol client over HTTP + WebSocket."""

    def __init__(self, cdp_url: str = DEFAULT_CDP_URL) -> None:
        self.cdp_url = cdp_url.rstrip("/")

    def list_pages(self) -> list[dict[str, Any]]:
        try:
            targets = _http_json(f"{self.cdp_url}/json")
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise CDPError(
                f"无法连接本机 Chrome CDP（{self.cdp_url}）：{exc}。"
                "请用 `chrome.exe --remote-debugging-port=9222` 启动已登录的 Chrome。"
            ) from exc
        return [t for t in targets if t.get("type") == "page"]

    def new_tab(self, url: str) -> dict[str, Any]:
        quoted = urllib.parse.quote(url, safe="")
        try:
            tab = _http_json(f"{self.cdp_url}/json/new?{quoted}", method="PUT", timeout=10.0)
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise CDPError(f"打开新标签页失败（{url}）：{exc}") from exc
        if not isinstance(tab, dict) or not tab.get("webSocketDebuggerUrl"):
            raise CDPError(f"打开新标签页后没有拿到调试通道：{tab!r}")
        return tab

    def close_tab(self, tab_id: str) -> None:
        try:
            _http_json(f"{self.cdp_url}/json/close/{tab_id}", timeout=5.0)
        except Exception:  # noqa: BLE001 - 关闭失败不影响结果
            pass

    async def evaluate(self, ws_url: str, expression: str, timeout: float = 15.0) -> Any:
        try:
            import websockets  # type: ignore[import-not-found]
        except ImportError as exc:
            raise CDPError(
                "需要可选依赖 `websockets`（pip install websockets）才能走 CDP 实时抓取。"
            ) from exc

        async def _run() -> Any:
            async with websockets.connect(ws_url, max_size=32 * 1024 * 1024) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "id": 1,
                            "method": "Runtime.evaluate",
                            "params": {
                                "expression": expression,
                                "returnByValue": True,
                                "awaitPromise": True,
                            },
                        }
                    )
                )
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw)
                    if msg.get("id") != 1:
                        continue
                    if "error" in msg:
                        raise CDPError(f"Runtime.evaluate 失败：{msg['error']}")
                    return msg.get("result", {}).get("result", {}).get("value")

        try:
            return await asyncio.wait_for(_run(), timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise CDPError(f"CDP 执行超时（{timeout:.0f}s）") from exc


# ----------------------------------------------------------------------
# pure parsers (unit-testable without a browser)
# ----------------------------------------------------------------------
def _clean(text: str) -> str:
    return (
        (text or "")
        .replace("\u200b", "")
        .replace("\xa0", " ")
        .replace("\r\n", "\n")
        .strip()
    )


def extract_percent(text: str) -> float | None:
    match = _PERCENT_RE.search(_clean(text))
    if not match:
        return None
    raw = match.group(1) or match.group(2) or ""
    try:
        return float(raw)
    except ValueError:
        return None


def extract_reset(text: str) -> str:
    match = _RESET_RE.search(_clean(text))
    return match.group(1).strip() if match else ""


def parse_gemini_usage(
    body_text: str,
    current_text: str = "",
    weekly_text: str = "",
    url: str = GEMINI_USAGE_URL,
    plan: str = "",
) -> GeminiUsage:
    """Parse the visible Gemini /usage page into structured data.

    ``body_text`` is the whole page text; ``current_text`` / ``weekly_text`` are
    the text of the two ``data-testid`` cards (more precise when available).
    Raises ``UsageError`` when no percentage can be found at all.
    """
    body = _clean(body_text)
    current = _clean(current_text) or body
    weekly = _clean(weekly_text)
    if not weekly:
        for marker in ("每周限额", "Weekly limit", "Weekly usage"):
            index = body.find(marker)
            if index >= 0:
                weekly = body[index + len(marker) :]
                break

    periods: list[UsagePeriod] = []
    current_percent = extract_percent(current)
    if current_percent is not None:
        periods.append(
            UsagePeriod(
                label="当前用量",
                used_percent=current_percent,
                reset=extract_reset(current),
                window="5 小时窗口",
            )
        )
    weekly_percent = extract_percent(weekly) if weekly else None
    if weekly_percent is not None:
        periods.append(
            UsagePeriod(
                label="每周限额",
                used_percent=weekly_percent,
                reset=extract_reset(weekly),
                window="一周总用量",
            )
        )

    if not periods:
        raise UsageError(
            "页面里没有找到“已使用 N%”。可能未登录、页面结构已更新，或 CDP 连到的不是 /usage 页面。"
        )

    if not plan:
        plan_match = _PLAN_RE.search(body)
        plan = plan_match.group(1) if plan_match else ""

    updated_match = _UPDATED_RE.search(body)
    updated = updated_match.group(1).strip() if updated_match else ""

    notes: list[str] = []
    if not plan:
        notes.append("页面未显示方案名")
    if len(periods) == 1 and not weekly:
        notes.append("未抓到每周限额卡片（可能页面只渲染了当前用量）")
    if any(not p.reset for p in periods):
        notes.append("部分额度周期没有抓到重置时间")
    notes.append("页面只显示百分比，未显示具体模型名与绝对上限")

    return GeminiUsage(
        plan=plan,
        updated=updated,
        periods=periods,
        url=url,
        captured_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        raw_text=body,
        notes=notes,
    )


def parse_notebooklm_usage(
    dialog_text: str,
    url: str = NOTEBOOKLM_URL,
    title: str = "",
) -> NotebookLMUsage:
    """Parse the ``Gemini Notebook AI 用量和限额`` dialog text."""
    text = _clean(dialog_text)
    if not text:
        raise UsageError("NotebookLM 用量对话框是空的。")
    if not title:
        first_line = text.splitlines()[0].strip()
        title = first_line if "用量" in first_line else "Gemini Notebook AI 用量和限额"

    # 当前周期在“每周限额”之前，每周周期在它之后。
    head, sep, tail = text.partition("每周限额")
    periods: list[UsagePeriod] = []
    current_percent = extract_percent(head)
    if current_percent is not None:
        periods.append(
            UsagePeriod(
                label="当前 Gemini Notebook AI 用量",
                used_percent=current_percent,
                reset=extract_reset(head),
                window="5 小时窗口",
            )
        )
    weekly_percent = extract_percent(tail) if sep else None
    if weekly_percent is not None:
        periods.append(
            UsagePeriod(
                label="每周限额",
                used_percent=weekly_percent,
                reset=extract_reset(tail),
                window="一周总用量",
            )
        )
    if not periods:
        raise UsageError("NotebookLM 用量对话框里没有找到“已使用 N%”。")

    return NotebookLMUsage(
        title=title,
        periods=periods,
        url=url,
        captured_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        raw_text=text,
    )


# ----------------------------------------------------------------------
# live capture
# ----------------------------------------------------------------------
_EXTRACT_JS = r"""
(() => {
  const clean = (s) => (s || '').replace(/\u200b/g, '').replace(/\xa0/g, ' ').trim();
  const byTestId = (id) => {
    const el = document.querySelector(`[data-testid="${id}"]`);
    return el ? clean(el.innerText || el.textContent) : '';
  };
  const h1 = [...document.querySelectorAll('h1')].find(el => /用量限额|Usage limits/i.test(el.innerText || ''));
  let plan = '';
  if (h1 && h1.parentElement) {
    plan = clean(h1.parentElement.innerText || '').replace(/用量限额|Usage limits/ig, '').trim();
  }
  return {
    url: location.href,
    ready: document.readyState,
    title: document.title,
    bodyText: clean(document.body.innerText).slice(0, 12000),
    currentText: byTestId('current-usage'),
    weeklyText: byTestId('weekly-usage'),
    updatedText: byTestId('usage-updated'),
    plan,
  };
})()
"""


async def _snapshot(client: CDPClient, ws_url: str, timeout: float = 12.0) -> dict[str, Any] | None:
    try:
        value = await client.evaluate(ws_url, _EXTRACT_JS, timeout=timeout)
    except CDPError:
        return None
    return value if isinstance(value, dict) else None


async def _wait_for_usage(
    client: CDPClient, ws_url: str, timeout: float = 30.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        snap = await _snapshot(client, ws_url)
        if snap:
            last = snap
            if snap.get("currentText") and extract_percent(str(snap.get("currentText"))):
                return snap
            if "accounts.google.com" in str(snap.get("url", "")):
                raise UsageError("Gemini 已跳到 Google 登录页，请先在 Chrome 里登录后再查。")
        await asyncio.sleep(1.0)
    if last and last.get("bodyText"):
        # 页面开了但结构不认识：把原文带回去，便于如实报告。
        return last
    raise UsageError(f"等待 /usage 页面渲染超时（{timeout:.0f}s），没有抓到任何文本。")


def _find_tab(pages: list[dict[str, Any]], url_part: str) -> dict[str, Any] | None:
    for tab in pages:
        if url_part in str(tab.get("url", "")):
            return tab
    return None


async def fetch_gemini_usage(
    cdp_url: str = DEFAULT_CDP_URL,
    timeout: float = 30.0,
    keep_tab: bool = False,
) -> GeminiUsage:
    client = CDPClient(cdp_url)
    pages = client.list_pages()
    tab = _find_tab(pages, "gemini.google.com/usage")
    opened = False
    if tab is not None and tab.get("webSocketDebuggerUrl"):
        # 已有 /usage 标签页可能被挂起/冻结，先探活；不应答就开新页。
        if await _snapshot(client, tab["webSocketDebuggerUrl"], timeout=5.0) is None:
            tab = None
    if tab is None or not tab.get("webSocketDebuggerUrl"):
        tab = client.new_tab(GEMINI_USAGE_URL)
        opened = True
    try:
        snap = await _wait_for_usage(client, tab["webSocketDebuggerUrl"], timeout=timeout)
        body = str(snap.get("bodyText") or "")
        current = str(snap.get("currentText") or "")
        weekly = str(snap.get("weeklyText") or "")
        url = str(snap.get("url") or GEMINI_USAGE_URL)
        if "gemini.google.com" not in url:
            raise UsageError(f"标签页不在 Gemini 域名下，而是 {url}")
        usage = parse_gemini_usage(
            body,
            current_text=current,
            weekly_text=weekly,
            url=url,
            plan=str(snap.get("plan") or ""),
        )
        updated_card = str(snap.get("updatedText") or "").strip()
        if updated_card and not usage.updated:
            usage.updated = updated_card
        return usage
    finally:
        if opened and not keep_tab:
            client.close_tab(str(tab.get("id", "")))


_NLM_JS = r"""
(async () => {
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const clean = (s) => (s || '').replace(/\u200b/g, '').replace(/\xa0/g, ' ').trim();
  const findUsageDialog = () => {
    const dialogs = [...document.querySelectorAll('[role="dialog"], mat-dialog-container, .mat-mdc-dialog-container')];
    return dialogs.find(d => /用量和限额|用量限额|Usage (?:and|&) limits/i.test(clean(d.innerText)));
  };
  let dlg = findUsageDialog();
  if (!dlg) {
    const menuOpen = [...document.querySelectorAll('[role="menu"]')]
      .some(m => { const r = m.getBoundingClientRect(); return r.width > 0 && r.height > 0; });
    if (!menuOpen) {
      const settings = [...document.querySelectorAll('button')]
        .find(b => /^(设置|Settings)$/i.test((b.getAttribute('aria-label') || '').trim()));
      if (!settings) {
        return {ok: false, stage: 'settings_button', url: location.href,
                bodyText: clean(document.body.innerText).slice(0, 1500)};
      }
      settings.click();
      await sleep(1200);
    }
    const items = [...document.querySelectorAll('[role="menuitem"], .mat-mdc-menu-item')]
      .filter(el => {
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
    const target = items.find(el => /(^|\n)\s*用量\s*$/m.test(clean(el.innerText))
      || /usage limits/i.test(clean(el.innerText)));
    if (!target) {
      document.body.click();
      return {ok: false, stage: 'menu_item', url: location.href,
              items: items.map(i => clean(i.innerText))};
    }
    target.click();
    await sleep(2200);
    dlg = findUsageDialog();
  }
  if (!dlg) {
    return {ok: false, stage: 'dialog', url: location.href,
            bodyText: clean(document.body.innerText).slice(-2500)};
  }
  const text = clean(dlg.innerText);
  // 读完关掉，不把用户的菜单/弹窗留在打开状态。
  const closeBtn = [...dlg.querySelectorAll('button')]
    .find(b => /关闭|close/i.test((b.getAttribute('aria-label') || '') + ' ' + clean(b.innerText)));
  if (closeBtn) closeBtn.click();
  return {ok: true, stage: 'dialog', url: location.href, text: text};
})()
"""


async def fetch_notebooklm_usage(
    cdp_url: str = DEFAULT_CDP_URL,
    timeout: float = 20.0,
    keep_tab: bool = False,
) -> NotebookLMUsage:
    """Read the NotebookLM (Gemini Notebook) usage dialog over CDP."""
    client = CDPClient(cdp_url)
    pages = client.list_pages()
    tab = None
    for host in NOTEBOOK_HOSTS:
        tab = _find_tab(pages, host)
        if tab:
            break
    opened = False
    if tab is not None and tab.get("webSocketDebuggerUrl"):
        # 用户已有的 Notebook 标签页可能被浏览器冻结（实测 F820... 无响应），
        # 探活失败就另开一个，避免在死页面上白等 20 秒。
        try:
            alive = await client.evaluate(tab["webSocketDebuggerUrl"], "1", timeout=5.0)
        except CDPError:
            alive = None
        if alive != 1:
            tab = None
    if tab is None or not tab.get("webSocketDebuggerUrl"):
        tab = client.new_tab(NOTEBOOKLM_URL)
        opened = True
    try:
        ws_url = tab["webSocketDebuggerUrl"]
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                ready = await client.evaluate(
                    ws_url,
                    "({url: location.href, ready: document.readyState, "
                    "hasSettings: !!document.querySelector('button[aria-label=\"设置\"], button[aria-label=\"Settings\"]')})",
                    timeout=8.0,
                )
            except CDPError:
                ready = None
            if isinstance(ready, dict) and ready.get("hasSettings"):
                break
            await asyncio.sleep(1.0)
        else:
            raise UsageError(
                f"NotebookLM 页面在 {timeout:.0f}s 内没有出现“设置”按钮（可能未登录或改版）。"
            )

        try:
            result = await client.evaluate(ws_url, _NLM_JS, timeout=max(25.0, timeout))
        except CDPError as exc:
            raise UsageError(f"NotebookLM 设置菜单自动化失败：{exc}") from exc
        if not isinstance(result, dict):
            raise UsageError("NotebookLM 设置菜单没有返回可读结果。")
        if not result.get("ok"):
            stage = result.get("stage")
            if stage == "menu_item":
                items = "、".join(str(x) for x in (result.get("items") or [])[:12]) or "(空)"
                raise UsageError(
                    "已打开 Gemini Notebook 的“设置”菜单，但没有找到“用量”入口。"
                    f"实测菜单项：{items}"
                )
            raise UsageError(
                f"NotebookLM 用量抓取卡在 `{stage}`：{result.get('url') or ''} "
                f"{result.get('bodyText') or ''}".strip()
            )
        text = _clean(str(result.get("text") or ""))
        return parse_notebooklm_usage(text, url=str(result.get("url") or NOTEBOOKLM_URL))
    finally:
        if opened and not keep_tab:
            client.close_tab(str(tab.get("id", "")))


# ----------------------------------------------------------------------
# report
# ----------------------------------------------------------------------
def format_gemini_usage(usage: GeminiUsage) -> str:
    plan = usage.plan or "方案名未显示"
    lines = [f"在线 Gemini 模型用量：{plan}（页面未标注具体模型，只有账户级百分比）"]
    for period in usage.periods:
        line = f"  {period.label}"
        if period.window:
            line += f"（{period.window}）"
        line += f"：已使用 {period.used_percent:g}%"
        if period.reset:
            line += f" / 重置时间：{period.reset}"
        lines.append(line)
    meta = f"  数据来源：{usage.url}"
    if usage.updated:
        meta += f"（{usage.updated}）"
    lines.append(meta)
    if usage.notes:
        lines.append(f"  说明：{'；'.join(usage.notes)}")
    return "\n".join(lines)


def format_notebooklm_usage(usage: NotebookLMUsage) -> str:
    lines = [f"NotebookLM 用量：{usage.title}"]
    for period in usage.periods:
        line = f"  {period.label}"
        if period.window:
            line += f"（{period.window}）"
        line += f"：已使用 {period.used_percent:g}%"
        if period.reset:
            line += f" / 重置时间：{period.reset}"
        lines.append(line)
    lines.append(f"  数据来源：{usage.url}（设置 → 用量）")
    return "\n".join(lines)


def collect_usage(
    cdp_url: str = DEFAULT_CDP_URL,
    include_notebooklm: bool = True,
    keep_tab: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Collect Gemini (required) and NotebookLM (best effort) usage."""
    report: dict[str, Any] = {
        "captured_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "cdp_url": cdp_url,
        "gemini": None,
        "gemini_error": "",
        "notebooklm": None,
        "notebooklm_error": "",
    }
    try:
        gemini = asyncio.run(
            fetch_gemini_usage(cdp_url=cdp_url, timeout=timeout, keep_tab=keep_tab)
        )
        report["gemini"] = gemini.to_dict()
        report["gemini_text"] = format_gemini_usage(gemini)
    except UsageError as exc:
        report["gemini_error"] = str(exc)
    except CDPError as exc:
        report["gemini_error"] = str(exc)

    if include_notebooklm and not report["gemini_error"]:
        try:
            nlm = asyncio.run(
                fetch_notebooklm_usage(cdp_url=cdp_url, timeout=20.0, keep_tab=keep_tab)
            )
            report["notebooklm"] = nlm.to_dict()
            report["notebooklm_text"] = format_notebooklm_usage(nlm)
        except UsageError as exc:
            report["notebooklm_error"] = str(exc)
        except CDPError as exc:
            report["notebooklm_error"] = str(exc)
    elif include_notebooklm:
        report["notebooklm_error"] = "Gemini 用量未抓成功，跳过 NotebookLM 查询。"
    return report


def main(argv: list[str] | None = None) -> int:
    from harness._stdio import force_utf8_stdio

    force_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="python -m harness.usage",
        description=(
            "查询 Antigravity 本地额度（默认，零 token）"
            "或 Gemini 网页端 / NotebookLM 用量（旧 Chrome CDP）"
        ),
    )
    parser.add_argument(
        "--source",
        choices=["antigravity", "gemini", "all"],
        default="antigravity",
        help=(
            "antigravity=本地凭据直连 Cloud Code 额度接口（默认，零 token）；"
            "gemini=旧 Chrome CDP 抓 Gemini/NotebookLM；all=两者都查"
        ),
    )
    parser.add_argument(
        "--endpoint",
        default=None,
        help="覆盖 Antigravity Cloud Code endpoint（调试用）",
    )
    parser.add_argument(
        "--credential-target",
        default=None,
        help="覆盖 Windows 凭据管理器 target（默认 gemini:antigravity）",
    )
    parser.add_argument("--cdp-url", default=DEFAULT_CDP_URL)
    parser.add_argument("--json", action="store_true", help="输出 JSON")
    parser.add_argument(
        "--no-notebooklm",
        action="store_true",
        help="只查 Gemini（仅 --source gemini/all）",
    )
    parser.add_argument(
        "--keep-tab",
        action="store_true",
        help="保留自动打开的标签页（仅 --source gemini/all）",
    )
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)

    antigravity_report: dict[str, Any] | None = None
    if args.source in ("antigravity", "all"):
        antigravity_report = collect_antigravity_usage(
            credential_target=args.credential_target,
            endpoint=args.endpoint,
            timeout=args.timeout,
        )

    legacy_report: dict[str, Any] | None = None
    if args.source in ("gemini", "all"):
        legacy_report = collect_usage(
            cdp_url=args.cdp_url,
            include_notebooklm=not args.no_notebooklm,
            keep_tab=args.keep_tab,
            timeout=args.timeout,
        )

    if args.json:
        if args.source == "antigravity":
            print(json.dumps(antigravity_report, ensure_ascii=False, indent=2))
        elif args.source == "gemini":
            print(json.dumps(legacy_report, ensure_ascii=False, indent=2))
        else:
            merged: dict[str, Any] = {
                "captured_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "source": "all",
            }
            merged.update(antigravity_report or {})
            merged.update(legacy_report or {})
            print(json.dumps(merged, ensure_ascii=False, indent=2))
    else:
        if antigravity_report is not None:
            if antigravity_report["antigravity"]:
                print(antigravity_report["antigravity_text"])
            else:
                print(
                    "Antigravity 用量：查不到 —— "
                    f"{antigravity_report['antigravity_error']}"
                )
        if legacy_report is not None:
            if args.source == "all":
                print()
            if legacy_report["gemini"]:
                print(legacy_report["gemini_text"])
            else:
                print(f"在线 Gemini 模型用量：抓不到 —— {legacy_report['gemini_error']}")
            if args.no_notebooklm:
                print("NotebookLM 用量：已跳过（--no-notebooklm）")
            elif legacy_report["notebooklm"]:
                print(legacy_report["notebooklm_text"])
            else:
                print(f"NotebookLM 用量：抓不到 —— {legacy_report['notebooklm_error']}")

    ok = False
    if antigravity_report is not None:
        ok = bool(antigravity_report["antigravity"]) or ok
    if legacy_report is not None:
        ok = bool(legacy_report["gemini"]) or ok
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
