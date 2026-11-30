"""Chrome DevTools Protocol (CDP) Adapters for Gemini Web & Deep Research.

Design rules:
1. NEVER launch headless Playwright to re-login (triggers Google anti-bot risk checks).
2. Always attach to the user's already-logged-in local Chrome started with:
     chrome --remote-debugging-port=9222
3. Detect login prompts / CAPTCHA walls and immediately surface `NEEDS_HUMAN`
   so the Harness circuit breaker pauses cleanly until the user clicks through.
4. Deep Research is modeled as a pure async long-running job (5–15 min) that
   returns a `job_id` immediately and polls for completion or Drive/Docs export.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..protocol import AdapterError, HealthStatus, JobState, JobStatus, ToolAdapter


@dataclass
class _CDPJob:
    job_id: str
    task: asyncio.Task[Path]
    output_path: Path
    status: JobState = JobState.RUNNING
    error: str = ""
    remediation: str = ""
    phase: str = "starting"
    progress: float = 0.0
    final_message: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


class GeminiWebCDPAdapter(ToolAdapter):
    """Attaches to a running Chrome instance via CDP to drive gemini.google.com."""

    name = "gemini_web"

    def __init__(
        self,
        output_dir: Path,
        cdp_url: str = "http://127.0.0.1:9222",
        target_url_prefix: str = "https://gemini.google.com",
    ) -> None:
        self.output_dir = Path(output_dir).resolve()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.cdp_url = cdp_url.rstrip("/")
        self.target_url_prefix = target_url_prefix
        self._jobs: dict[str, _CDPJob] = {}

    def _list_cdp_targets(self) -> list[dict[str, Any]]:
        req = urllib.request.Request(f"{self.cdp_url}/json", method="GET")
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    async def health_check(self) -> HealthStatus:
        try:
            targets = await asyncio.to_thread(self._list_cdp_targets)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"无法连接到本机 Chrome CDP ({self.cdp_url}): {exc}",
                remediation=(
                    "请先用调试端口启动已登录 Pro 账号的日常 Chrome：\n"
                    "  macOS: /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome --remote-debugging-port=9222\n"
                    "  Windows: chrome.exe --remote-debugging-port=9222\n"
                    "并保持 gemini.google.com 已登录状态。"
                ),
            )
        gemini_tabs = [t for t in targets if str(t.get("url", "")).startswith(self.target_url_prefix)]
        if not gemini_tabs:
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"Chrome CDP 已连接，但未找到已打开的 {self.target_url_prefix} 标签页。",
                remediation=f"请在该 Chrome 窗口中打开 {self.target_url_prefix} 并确认已登录 Pro 账号。",
            )
        return HealthStatus(adapter_name=self.name, healthy=True, reason=f"tabs={len(gemini_tabs)}")

    async def _cdp_eval(self, ws_url: str, expression: str) -> Any:
        try:
            import websockets  # type: ignore[import-not-found]
        except ImportError as exc:
            raise AdapterError(
                "Live CDP mode requires optional dependency `websockets`. "
                "Install via `pip install websockets` or run in `--mode dry-run`."
            ) from exc

        async with websockets.connect(ws_url, max_size=16 * 1024 * 1024) as ws:
            req = {
                "id": 1,
                "method": "Runtime.evaluate",
                "params": {"expression": expression, "returnByValue": True, "awaitPromise": True},
            }
            await ws.send(json.dumps(req))
            while True:
                raw = await ws.recv()
                msg = json.loads(raw)
                if msg.get("id") == 1:
                    if "error" in msg:
                        raise AdapterError(f"CDP Runtime.evaluate error: {msg['error']}")
                    return msg.get("result", {}).get("result", {}).get("value")

    async def _execute_cdp_prompt(
        self,
        job_id: str,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any],
        output_path: Path,
    ) -> Path:
        targets = await asyncio.to_thread(self._list_cdp_targets)
        tab = next((t for t in targets if str(t.get("url", "")).startswith(self.target_url_prefix)), None)
        if not tab or "webSocketDebuggerUrl" not in tab:
            raise PermissionError("未找到可用的 Gemini 标签页或调试通道，请检查 Chrome 窗口。")

        ws_url = tab["webSocketDebuggerUrl"]
        # Check for CAPTCHA or sign-in gate before injecting prompt
        page_guard = await self._cdp_eval(
            ws_url,
            "({url: location.href, hasCaptcha: !!document.querySelector('iframe[src*=\"recaptcha\"]')})",
        )
        if isinstance(page_guard, dict):
            if page_guard.get("hasCaptcha") or "accounts.google.com" in str(page_guard.get("url", "")):
                raise PermissionError("检测到 Google 登录页或验证码风控，请手动完成后恢复。")

        manifest = json.loads(Path(input_file_path).read_text(encoding="utf-8"))
        # Build a concise prompt referencing input file metadata (or summaries if small)
        prompt_lines = [
            f"[Harness Task: {task_type}]",
            manifest.get("instruction", ""),
        ]
        if manifest.get("input_artifacts"):
            prompt_lines.append("Input artifacts:")
            for k, info in manifest["input_artifacts"].items():
                p = Path(info["path"])
                snippet = p.read_text(encoding="utf-8", errors="replace")[:4000] if p.exists() else ""
                prompt_lines.append(f"\n--- {k} ({p.name}) ---\n{snippet}")
        prompt_text = "\n".join(prompt_lines)

        # Inject prompt into Gemini web composer and wait for completion
        js_submit = f"""
        (async () => {{
          const box = document.querySelector('div.ql-editor[contenteditable="true"], rich-textarea [contenteditable="true"]');
          if (!box) return {{ok: false, reason: 'composer_not_found'}};
          box.focus();
          box.innerText = {json.dumps(prompt_text)};
          box.dispatchEvent(new InputEvent('input', {{bubbles: true}}));
          await new Promise(r => setTimeout(r, 400));
          let btn = null;
          for (let i = 0; i < 20 && !btn; i++) {{
            btn = document.querySelector('button[aria-label="发送"], button[aria-label*="Send"], button.send-button, button[aria-label*="发送"], button[aria-label*="送信"]');
            if (!btn) await new Promise(r => setTimeout(r, 150));
          }}
          if (!btn) return {{ok: false, reason: 'send_button_not_found'}};
          btn.click();
          return {{ok: true}};
        }})()
        """
        submit_res = await self._cdp_eval(ws_url, js_submit)
        if not isinstance(submit_res, dict) or not submit_res.get("ok"):
            raise AdapterError(f"Gemini Web DOM 注入失败（前端选择器可能已更新）: {submit_res}")

        # Poll for response stabilization
        wait_sec = int(params.get("response_wait_sec", 20))
        await asyncio.sleep(wait_sec)
        js_read = """
        (() => {
          const nodes = document.querySelectorAll('message-content, .model-response-text');
          if (!nodes.length) return '';
          return nodes[nodes.length - 1].innerText || '';
        })()
        """
        reply_text = str(await self._cdp_eval(ws_url, js_read) or "").strip()
        if not reply_text:
            raise AdapterError("未能从 Gemini 网页版提取到回复内容。")

        output_path.write_text(f"# Gemini Web Output ({job_id})\n\n{reply_text}\n", encoding="utf-8")
        return output_path

    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        params = params or {}
        job_id = f"{self.name}_{uuid.uuid4().hex[:10]}"
        out_path = self.output_dir / f"{job_id}_output.md"
        task = asyncio.create_task(
            self._execute_cdp_prompt(job_id, task_type, input_file_path, params, out_path)
        )
        self._jobs[job_id] = _CDPJob(job_id=job_id, task=task, output_path=out_path)
        return job_id

    async def poll(self, job_id: str) -> JobStatus:
        job = self._jobs.get(job_id)
        if job is None:
            raise AdapterError(f"Unknown CDP job_id: {job_id}")

        if not job.task.done():
            return JobStatus(job_id=job_id, status=JobState.RUNNING, progress=0.5, message="CDP task running")

        exc = job.task.exception()
        if exc is not None:
            if isinstance(exc, PermissionError):
                job.status = JobState.NEEDS_HUMAN
                job.remediation = "请在已打开的 Chrome 窗口中处理登录态或验证码，然后恢复执行。"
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
        return JobStatus(job_id=job_id, status=JobState.DONE, progress=1.0, message="completed")

    async def fetch(self, job_id: str) -> Path:
        job = self._jobs.get(job_id)
        if job is None or job.status != JobState.DONE:
            raise AdapterError(f"CDP job {job_id} is not completed.")
        return job.output_path


class _CDPSession:
    """One persistent websocket per job (opening a socket per eval is fragile)."""

    def __init__(self, ws_url: str) -> None:
        self.ws_url = ws_url
        self._ws: Any = None
        self._seq = 0

    async def __aenter__(self) -> "_CDPSession":
        try:
            import websockets  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise AdapterError(
                "Live CDP mode requires optional dependency `websockets`. "
                "Install via `pip install websockets`."
            ) from exc
        self._ws = await websockets.connect(self.ws_url, max_size=64 * 1024 * 1024)
        await self.send("Runtime.enable")
        await self.send("Page.enable")
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._ws is not None:
            await self._ws.close()

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._seq += 1
        req_id = self._seq
        await self._ws.send(json.dumps({"id": req_id, "method": method, "params": params or {}}))
        while True:
            msg = json.loads(await self._ws.recv())
            if msg.get("id") != req_id:
                continue
            if "error" in msg:
                raise AdapterError(f"CDP {method} error: {msg['error']}")
            return msg.get("result", {})

    async def eval(self, expression: str) -> Any:
        result = await self.send(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": True},
        )
        payload = result.get("result", {})
        if payload.get("subtype") == "error":
            raise AdapterError(f"JS error: {payload.get('description', '')[:500]}")
        return payload.get("value")


_DR_STATE_JS = r"""
(() => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const pan = document.querySelector('deep-research-immersive-panel') || document;
  const md = pan.querySelector('#extended-response-markdown-content')
          || pan.querySelector('message-content#extended-response-message-content .markdown');
  const buttons = [...document.querySelectorAll('button')].filter(vis);
  const stop = buttons.find(b => !b.disabled && /停止回答|停止研究|停止生成|\bStop\b/i.test(
      (b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')));
  const starts = buttons.filter(b => /开始研究|Start research/i.test(
      (b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')));
  const start = starts.find(b => !b.disabled) || starts[0] || null;
  const chips = [...document.querySelectorAll('button[aria-label*="Deep Research"], input-companion-chip')]
      .filter(vis);
  const chip = chips.find(e => /Deep\s*Research/i.test(
      (e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '')));
  const mcs = [...pan.querySelectorAll('message-content')];
  return {
    url: location.href,
    composer: !!document.querySelector('div.ql-editor[contenteditable="true"], rich-textarea [contenteditable="true"]'),
    sign_in: /accounts\.google\.com/.test(location.href) || !!document.querySelector('a[href*="ServiceLogin"]'),
    captcha: !!document.querySelector('iframe[src*="recaptcha"]'),
    has_stop: !!stop,
    stop_label: stop ? clean(stop.getAttribute('aria-label') || stop.innerText) : '',
    has_start: !!start,
    start_disabled: start ? !!start.disabled : null,
    start_label: start ? clean(start.getAttribute('aria-label') || start.innerText) : '',
    chip_active: !!chip,
    chip_label: chip ? clean(chip.getAttribute('aria-label') || chip.innerText) : '',
    report_chars: md ? (md.innerText || '').length : 0,
    report_title: md && md.querySelector('h1') ? clean(md.querySelector('h1').innerText) : '',
    end_marker: !!pan.querySelector('.end-of-report-marker'),
    used_sources: pan.querySelectorAll('.source-list.used-sources browse-web-item a[href]').length,
    unused_sources: pan.querySelectorAll('.source-list.unused-sources browse-web-item a[href]').length,
    mc_count: mcs.length,
    last_mc_text: mcs.length ? (mcs[mcs.length - 1].innerText || '') : '',
    body_tail: clean((document.body && document.body.innerText) || '').slice(-300)
  };
})()
"""


_DR_ENTER_JS = r"""
(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const chipNow = () => {
    const chips = [...document.querySelectorAll('button[aria-label*="Deep Research"], input-companion-chip')].filter(vis);
    return chips.find(e => /Deep\s*Research/i.test((e.getAttribute('aria-label') || '') + ' ' + (e.innerText || '')));
  };
  const already = chipNow();
  if (already) return {ok: true, already: true,
    chip: clean(already.getAttribute('aria-label') || already.innerText)};

  const tool = document.querySelector(
    'button[aria-label="上传和工具"], button[aria-label="Upload and tools"], button[aria-label*="上传和工具"]');
  if (!tool) return {ok: false, reason: 'tool_button_not_found',
    tail: clean((document.body && document.body.innerText) || '').slice(-200)};

  let menuItems = [];
  for (let attempt = 0; attempt < 4; attempt++) {
    tool.click();
    await sleep(900);
    menuItems = [...document.querySelectorAll('[role="menuitem"]')].filter(vis);
    if (menuItems.length) break;
  }
  if (!menuItems.length) return {ok: false, reason: 'tools_menu_not_open',
    tail: clean((document.body && document.body.innerText) || '').slice(-250)};

  let drItem = menuItems.find(e => /Deep\s*Research/i.test(clean(e.innerText)));
  if (drItem) {
    (drItem.closest('button,[role="menuitem"]') || drItem).click();
    await sleep(700);
  } else {
    const more = menuItems.find(e => /更多工具|More tools/i.test(clean(e.innerText)));
    if (!more) return {ok: false, reason: 'more_tools_not_found',
      items: menuItems.map(e => clean(e.innerText).slice(0, 40))};
    more.click();
    await sleep(1300);
  }
  await sleep(500);

  if (!drItem) {
    let leaf = [...document.querySelectorAll('body *')].filter(e =>
      vis(e) && /^Deep\s*Research$/i.test(clean(e.textContent)) &&
      ![...e.children].some(c => /^Deep\s*Research$/i.test(clean(c.textContent))));
    if (!leaf.length) {
      // some builds expose the entry as a role=menuitem but with padding text
      leaf = [...document.querySelectorAll('[role="menuitem"], button')].filter(e =>
        vis(e) && /^\s*Deep\s*Research\s*$/i.test(clean(e.innerText)));
    }
    if (!leaf.length) return {ok: false, reason: 'dr_entry_not_found',
      items: menuItems.map(e => clean(e.innerText).slice(0, 40)),
      tail: clean((document.body && document.body.innerText) || '').slice(-250)};

    const target = leaf[leaf.length - 1];
    (target.closest('button,[role="menuitem"]') || target).click();
  }
  for (let i = 0; i < 24; i++) {
    await sleep(500);
    const chip = chipNow();
    if (chip) return {ok: true, already: false,
      chip: clean(chip.getAttribute('aria-label') || chip.innerText)};
  }
  return {ok: false, reason: 'chip_not_activated',
    tail: clean((document.body && document.body.innerText) || '').slice(-250)};
})()
"""


_DR_SUBMIT_JS = r"""
(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const box = document.querySelector(
    'div.ql-editor[contenteditable="true"], rich-textarea [contenteditable="true"]');
  if (!box) return {ok: false, reason: 'composer_not_found'};
  const prompt = __PROMPT_JSON__;
  box.focus();
  box.innerText = prompt;
  box.dispatchEvent(new InputEvent('input', {bubbles: true, inputType: 'insertText', data: prompt}));
  await sleep(800);
  let btn = null;
  for (let i = 0; i < 40 && !btn; i++) {
    btn = [...document.querySelectorAll('button')].filter(vis).find(b => !b.disabled &&
      /发送|\bSend\b|送信/i.test((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')));
    if (!btn) await sleep(200);
  }
  if (!btn) return {ok: false, reason: 'send_button_not_found',
    tail: ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').slice(-250)};
  btn.click();
  return {ok: true};
})()
"""


_DR_CLICK_START_JS = r"""
(() => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const mcs = [...document.querySelectorAll('message-content')];
  const plan = mcs.length ? (mcs[mcs.length - 1].innerText || '') : '';
  const btn = [...document.querySelectorAll('button')].filter(vis).find(b => !b.disabled &&
    /开始研究|Start research/i.test((b.getAttribute('aria-label') || '') + ' ' + (b.innerText || '')));
  if (!btn) return {ok: false, plan: plan};
  btn.click();
  return {ok: true, plan: plan};
})()
"""


_DR_PLAN_TEXT_JS = r"""
(() => {
  const mcs = [...document.querySelectorAll('message-content')];
  if (mcs.length) return mcs[mcs.length - 1].innerText || '';
  return (document.body && document.body.innerText) || '';
})()
"""


_DR_EXTRACT_JS = r"""
(() => {
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const pan = document.querySelector('deep-research-immersive-panel') || document;
  const md = pan.querySelector('#extended-response-markdown-content')
          || pan.querySelector('message-content#extended-response-message-content .markdown');
  if (!md) return {ok: false, reason: 'report_body_not_found'};

  const readSources = sel => [...pan.querySelectorAll(sel + ' browse-web-item a[href]')].map(a => ({
    domain: a.querySelector('.display-name') ? clean(a.querySelector('.display-name').innerText) : '',
    title: a.querySelector('.sub-title') ? clean(a.querySelector('.sub-title').innerText) : '',
    url: a.href,
    text: clean(a.innerText).replace(/\s*在新窗口中打开\s*$/, '')
  }));
  const used = readSources('.source-list.used-sources');
  const unused = readSources('.source-list.unused-sources');

  const inline = el => {
    let out = '';
    for (const n of el.childNodes) {
      if (n.nodeType === 3) { out += n.textContent.replace(/\s+/g, ' '); continue; }
      if (n.nodeType !== 1) continue;
      const tag = n.tagName;
      if (tag === 'SOURCE-FOOTNOTE') {
        const sup = n.querySelector('sup[data-turn-source-index]');
        if (sup) out += '[' + sup.getAttribute('data-turn-source-index') + ']';
        continue;
      }
      if (tag === 'SOURCES-CAROUSEL-INLINE') continue;
      if (tag === 'BR') { out += '\n'; continue; }
      if (tag === 'STRONG' || tag === 'B') { out += '**' + inline(n) + '**'; continue; }
      if (tag === 'EM' || tag === 'I') { out += '*' + inline(n) + '*'; continue; }
      if (tag === 'CODE') { out += '`' + clean(n.innerText) + '`'; continue; }
      if (tag === 'A') { out += '[' + inline(n) + '](' + n.href + ')'; continue; }
      out += inline(n);
    }
    return out;
  };

  const table = t => {
    const rows = [...t.querySelectorAll('tr')].map(tr =>
      [...tr.querySelectorAll('th,td')].map(c => clean(c.innerText).replace(/\|/g, '\\|')));
    if (!rows.length) return '';
    return [rows[0], rows[0].map(() => '---'), ...rows.slice(1)]
      .map(r => '| ' + r.join(' | ') + ' |').join('\n');
  };

  const blocks = [];
  const walk = el => {
    for (const n of el.children) {
      const tag = n.tagName;
      if (tag === 'SOURCES-CAROUSEL-INLINE') continue;
      if (/^H[1-6]$/.test(tag)) {
        blocks.push('#'.repeat(Number(tag[1])) + ' ' + clean(n.innerText));
      } else if (tag === 'P') {
        const t = inline(n).trim();
        if (t) blocks.push(t);
      } else if (tag === 'UL' || tag === 'OL') {
        const items = [...n.querySelectorAll(':scope > li')].map((li, i) =>
          (tag === 'OL' ? (i + 1) + '. ' : '- ') + inline(li).trim().replace(/\n/g, '\n  '));
        if (items.length) blocks.push(items.join('\n'));
      } else if (tag === 'TABLE') {
        const t = table(n);
        if (t) blocks.push(t);
      } else if (tag === 'BLOCKQUOTE') {
        blocks.push('> ' + inline(n).trim());
      } else if (tag === 'PRE') {
        blocks.push('```\n' + n.innerText.trim() + '\n```');
      } else if (tag === 'DIV' && /horizontal-scroll-wrapper/.test(n.className || '')) {
        const t = n.querySelector('table');
        if (t) { const s = table(t); if (s) blocks.push(s); }
      } else if (['H1','H2','H3','H4','H5','H6','P','UL','OL','TABLE','DIV'].includes(tag)) {
        walk(n);
      } else {
        const t = inline(n).trim();
        if (t) blocks.push(t);
      }
    }
  };
  walk(md);

  const h1 = md.querySelector('h1');
  const titleEl = pan.querySelector('h2.title-text');
  return {
    ok: true,
    url: location.href,
    report_title: h1 ? clean(h1.innerText) : '',
    topic: titleEl ? clean(titleEl.innerText) : '',
    body_chars: (md.innerText || '').length,
    markdown: blocks.join('\n\n'),
    used_sources: used,
    unused_sources: unused
  };
})()
"""


class DeepResearchCDPAdapter(GeminiWebCDPAdapter):
    """Deep Research over CDP: enter DR mode, confirm the plan, wait for a stable
    report (stop button gone + body stable), then extract title/body/sources.

    Each job gets its own tab by default, so an in-flight research conversation in
    the user's browser is never navigated away or reused.
    """

    name = "deep_research"
    DEFAULT_PLAN_WAIT_SEC = 240
    DEFAULT_JOB_TIMEOUT_SEC = 1800
    DEFAULT_POLL_INTERVAL_SEC = 3.0
    DEFAULT_STABLE_POLLS = 3

    def __init__(
        self,
        output_dir: Path,
        cdp_url: str = "http://127.0.0.1:9222",
        drive_export_dir: Path | None = None,
        target_url_prefix: str = "https://gemini.google.com",
        fresh_tab: bool = True,
        keep_tab_open: bool = False,
    ) -> None:
        super().__init__(output_dir=output_dir, cdp_url=cdp_url, target_url_prefix=target_url_prefix)
        self.drive_export_dir = Path(drive_export_dir).expanduser() if drive_export_dir else None
        self.fresh_tab = fresh_tab
        self.keep_tab_open = keep_tab_open

    async def health_check(self) -> HealthStatus:
        try:
            targets = await asyncio.to_thread(self._list_cdp_targets)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return HealthStatus(
                adapter_name=self.name,
                healthy=False,
                reason=f"无法连接到本机 Chrome CDP ({self.cdp_url}): {exc}",
                remediation="请用 --remote-debugging-port=9222 启动已登录 Pro 账号的 Chrome。",
            )
        if self.fresh_tab:
            return HealthStatus(adapter_name=self.name, healthy=True,
                                reason=f"cdp=ok, tabs={len(targets)}, mode=new-tab")
        tabs = [t for t in targets if str(t.get("url", "")).startswith(self.target_url_prefix)]
        if not tabs:
            return HealthStatus(adapter_name=self.name, healthy=False,
                                reason=f"未找到 {self.target_url_prefix} 标签页。",
                                remediation="打开 gemini.google.com 并确认已登录。")
        return HealthStatus(adapter_name=self.name, healthy=True, reason=f"tabs={len(tabs)}")

    # -- CDP plumbing -------------------------------------------------
    def _new_tab(self, url: str = "about:blank") -> dict[str, Any]:
        req = urllib.request.Request(f"{self.cdp_url}/json/new?{url}", method="PUT")
        with urllib.request.urlopen(req, timeout=10.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _close_tab(self, target_id: str) -> None:
        try:
            req = urllib.request.Request(f"{self.cdp_url}/json/close/{target_id}", method="GET")
            with urllib.request.urlopen(req, timeout=5.0):
                pass
        except (urllib.error.URLError, TimeoutError, OSError):
            pass

    async def _pick_ws_url(self) -> tuple[str, str | None]:
        if self.fresh_tab:
            tab = await asyncio.to_thread(self._new_tab, "about:blank")
            return tab["webSocketDebuggerUrl"], tab.get("id")
        targets = await asyncio.to_thread(self._list_cdp_targets)
        tab = next((t for t in targets if str(t.get("url", "")).startswith(self.target_url_prefix)), None)
        if not tab or "webSocketDebuggerUrl" not in tab:
            raise AdapterError("未找到可用的 Gemini 标签页。")
        return tab["webSocketDebuggerUrl"], None

    # -- main flow ----------------------------------------------------
    async def submit(
        self,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any] | None = None,
    ) -> str:
        params = dict(params or {})
        job_id = f"{self.name}_{uuid.uuid4().hex[:10]}"
        out_path = self.output_dir / f"{job_id}_output.md"
        job = _CDPJob(job_id=job_id, task=None, output_path=out_path)  # type: ignore[arg-type]
        job.task = asyncio.create_task(
            self._run_deep_research(job, task_type, input_file_path, params, out_path)
        )
        self._jobs[job_id] = job
        return job_id

    async def _run_deep_research(
        self,
        job: _CDPJob,
        task_type: str,
        input_file_path: Path,
        params: dict[str, Any],
        output_path: Path,
    ) -> Path:
        plan_wait = float(params.get("plan_wait_sec", self.DEFAULT_PLAN_WAIT_SEC))
        job_timeout = float(params.get("job_timeout_sec", self.DEFAULT_JOB_TIMEOUT_SEC))
        interval = float(params.get("poll_interval_sec", self.DEFAULT_POLL_INTERVAL_SEC))
        stable_needed = int(params.get("stable_polls", self.DEFAULT_STABLE_POLLS))
        min_chars = int(params.get("min_report_chars", 200))
        keep_tab = bool(params.get("keep_tab_open", self.keep_tab_open))

        manifest = json.loads(Path(input_file_path).read_text(encoding="utf-8"))
        prompt_lines = [f"[Harness Task: {task_type}]", manifest.get("instruction", "")]
        for k, info in (manifest.get("input_artifacts") or {}).items():
            p = Path(info["path"])
            snippet = p.read_text(encoding="utf-8", errors="replace")[:4000] if p.exists() else ""
            prompt_lines.append(f"\n--- {k} ({p.name}) ---\n{snippet}")
        prompt_text = "\n".join(prompt_lines)

        ws_url, tab_id = await self._pick_ws_url()
        try:
            async with _CDPSession(ws_url) as cdp:
                # 1. fresh conversation
                job.phase, job.progress = "page_loading", 0.03
                await cdp.send("Page.navigate", {"url": "https://gemini.google.com/app"})
                state = await self._wait_page_ready(cdp, timeout=60.0)
                if state.get("sign_in"):
                    raise PermissionError("检测到 Google 登录页，请手动登录后恢复。")
                if state.get("captcha"):
                    raise PermissionError("检测到 reCAPTCHA 风控，请手动完成验证后恢复。")

                # 2. enter Deep Research mode and verify the chip
                job.phase, job.progress = "entering_mode", 0.06
                entered = await cdp.eval(_DR_ENTER_JS)
                if not isinstance(entered, dict) or not entered.get("ok"):
                    raise AdapterError(f"进入 Deep Research 模式失败: {entered}")
                job.metadata["mode_chip"] = entered.get("chip", "")
                job.progress = 0.10

                # 3. send the query while in DR mode
                job.phase = "submitting"
                submit = await cdp.eval(_DR_SUBMIT_JS.replace("__PROMPT_JSON__", json.dumps(prompt_text)))
                if not isinstance(submit, dict) or not submit.get("ok"):
                    raise AdapterError(f"Deep Research 提示词注入失败: {submit}")

                # 4. plan confirmation: wait for 开始研究, click it, then verify the
                # research transition. Plan generation itself also shows "停止回答",
                # so `has_stop` MUST NOT be treated as "research started".
                job.phase, job.progress = "planning", 0.15
                plan_text = ""
                started = time.monotonic()
                start_confirmed = False
                click_attempts = 0
                while time.monotonic() - started < plan_wait:
                    st = await cdp.eval(_DR_STATE_JS) or {}
                    if st.get("has_start") and not st.get("start_disabled"):
                        plan_text = plan_text or str(await cdp.eval(_DR_PLAN_TEXT_JS) or "")
                        clicked = await cdp.eval(_DR_CLICK_START_JS)
                        if isinstance(clicked, dict) and clicked.get("ok"):
                            click_attempts += 1
                            # a click is not proof: wait until research really begins
                            transition_deadline = time.monotonic() + 30.0
                            while time.monotonic() < transition_deadline:
                                st2 = await cdp.eval(_DR_STATE_JS) or {}
                                if st2.get("has_stop") or int(st2.get("report_chars") or 0) > 0:
                                    start_confirmed = True
                                    break
                                # button re-enabled => click did not register
                                if st2.get("has_start") and not st2.get("start_disabled"):
                                    break
                                await asyncio.sleep(interval)
                            if start_confirmed:
                                break
                            if click_attempts >= 3:
                                break
                            continue
                    await asyncio.sleep(interval)

                if not start_confirmed:
                    final_st = await cdp.eval(_DR_STATE_JS) or {}
                    # a very fast research run may already have produced the report
                    if int(final_st.get("report_chars") or 0) >= min_chars or final_st.get("has_stop"):
                        start_confirmed = True
                        plan_text = plan_text or str(await cdp.eval(_DR_PLAN_TEXT_JS) or "")
                if not start_confirmed:
                    # plan-text fallback: never pretend research ran
                    job.phase = "plan_only"
                    plan_text = str(await cdp.eval(_DR_PLAN_TEXT_JS) or "")
                    body = [
                        "# Deep Research 研究计划（未启动）", "",
                        f"> 在 {plan_wait:.0f}s 内未出现“开始研究”按钮；以下是从页面回退取得的计划文本。",
                        "> 研究尚未开始，没有任何报告内容。", "",
                        plan_text.strip() or "(页面上没有可提取的计划文本)",
                    ]
                    output_path.write_text("\n".join(body), encoding="utf-8")
                    job.metadata.update({"plan_only": True, "plan_chars": len(plan_text)})
                    job.final_message = f"plan_only ({len(plan_text)} chars), 未启动研究"
                    job.progress = 1.0
                    return output_path

                job.metadata["plan_chars"] = len(plan_text)
                job.progress = 0.25

                # 5. wait for completion: stop button gone + report body stable
                job.phase = "researching"
                research_started = time.monotonic()
                last_chars = -1
                stable = 0
                final_state: dict[str, Any] = {}
                while True:
                    elapsed = time.monotonic() - research_started
                    if elapsed > job_timeout:
                        raise AdapterError(
                            f"Deep Research 超时（{job_timeout:.0f}s）：未等到停止按钮消失且报告稳定。"
                            f"最后状态: {json.dumps(final_state, ensure_ascii=False)[:500]}"
                        )
                    st = await cdp.eval(_DR_STATE_JS) or {}
                    final_state = st
                    chars = int(st.get("report_chars") or 0)
                    if st.get("has_stop"):
                        stable = 0
                        last_chars = chars
                    else:
                        if chars >= min_chars and chars == last_chars:
                            stable += 1
                        else:
                            stable = 0
                        last_chars = chars
                        if stable >= stable_needed:
                            break
                    # progress 0.25 -> 0.85 on a 7-minute nominal budget
                    job.progress = min(0.85, 0.25 + 0.60 * min(1.0, elapsed / 420.0))
                    job.metadata.update({
                        "report_chars": chars,
                        "has_stop": bool(st.get("has_stop")),
                        "stable_polls": stable,
                        "used_sources": int(st.get("used_sources") or 0),
                    })
                    await asyncio.sleep(interval)

                job.metadata.update({
                    "report_chars": int(final_state.get("report_chars") or 0),
                    "has_stop": bool(final_state.get("has_stop")),
                    "has_end_marker": bool(final_state.get("end_marker")),
                    "stable_polls": stable,
                    "used_sources": int(final_state.get("used_sources") or 0),
                })

                # 6. extraction
                job.phase, job.progress = "extracting", 0.92
                report = await cdp.eval(_DR_EXTRACT_JS)
                if not isinstance(report, dict) or not report.get("ok"):
                    raise AdapterError(f"报告提取失败: {report}")
                markdown = str(report.pop("markdown") or "")
                if len(markdown) < min_chars:
                    raise AdapterError(f"报告正文过短（{len(markdown)} chars），拒绝落盘。")

                report["has_stop"] = bool(final_state.get("has_stop"))
                report["has_end_marker"] = bool(final_state.get("end_marker"))
                report["plan_chars"] = len(plan_text)
                report["job_id"] = job.job_id
                report["extracted_at"] = time.strftime("%Y-%m-%d %H:%M:%S")

                # Avoid a duplicated H1: the extracted body usually starts with one.
                lines: list[str] = []
                if not markdown.lstrip().startswith("# "):
                    lines += [f"# {report.get('report_title') or report.get('topic') or job.job_id}", ""]
                lines += [
                    f"> 会话: {report.get('url', '')}",
                    f"> 主题: {report.get('topic', '')}",
                    f"> 正文: {report.get('body_chars', len(markdown))} chars | "
                    f"来源: {len(report.get('used_sources') or [])} used / "
                    f"{len(report.get('unused_sources') or [])} browsed",
                    "", "<!-- report body -->", "", markdown,
                ]
                if report.get("used_sources"):
                    lines += ["", "---", "", "## 报告中使用的来源", ""]
                    for i, s in enumerate(report["used_sources"], 1):
                        lines.append(f"{i}. [{s.get('title') or s.get('domain')}]({s['url']}) — {s.get('domain', '')}")
                if report.get("unused_sources"):
                    lines += ["", "## 已浏览但未使用的来源", ""]
                    for s in report["unused_sources"]:
                        lines.append(f"- [{s.get('title') or s.get('domain')}]({s['url']}) — {s.get('domain', '')}")

                output_path.write_text("\n".join(lines), encoding="utf-8")
                json_path = self.output_dir / f"{job.job_id}_report.json"
                report["markdown"] = markdown
                json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

                # Drive is optional: copy only when the mount actually exists.
                if self.drive_export_dir and self.drive_export_dir.is_dir():
                    shutil.copy2(output_path, self.drive_export_dir / output_path.name)
                    shutil.copy2(json_path, self.drive_export_dir / json_path.name)
                    job.metadata["drive_export"] = str(self.drive_export_dir)
                elif self.drive_export_dir:
                    job.metadata["drive_export"] = "skipped (Drive dir not mounted)"

                job.metadata.update({
                    "report_chars": report.get("body_chars", len(markdown)),
                    "report_title": report.get("report_title", ""),
                    "used_sources": len(report.get("used_sources") or []),
                    "unused_sources": len(report.get("unused_sources") or []),
                    "json_path": str(json_path),
                    "tab_id": tab_id,
                })
                job.final_message = (
                    f"completed: {report.get('body_chars', len(markdown))} chars, "
                    f"{len(report.get('used_sources') or [])} sources"
                )
                job.progress = 1.0
                return output_path
        finally:
            if tab_id and not keep_tab:
                await asyncio.to_thread(self._close_tab, tab_id)

    async def _wait_page_ready(self, cdp: _CDPSession, timeout: float) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        last: dict[str, Any] = {}
        while time.monotonic() < deadline:
            last = await cdp.eval(_DR_STATE_JS) or {}
            if last.get("sign_in") or last.get("captcha"):
                return last
            if last.get("composer"):
                return last
            await asyncio.sleep(1.0)
        raise AdapterError(f"Gemini 页面在 {timeout:.0f}s 内未就绪: {json.dumps(last, ensure_ascii=False)[:400]}")

    async def poll(self, job_id: str) -> JobStatus:
        job = self._jobs.get(job_id)
        if job is None:
            raise AdapterError(f"Unknown CDP job_id: {job_id}")

        if not job.task.done():
            return JobStatus(job_id=job_id, status=JobState.RUNNING, progress=job.progress,
                             message=job.phase, metadata=dict(job.metadata))

        exc = job.task.exception()
        if exc is not None:
            if isinstance(exc, PermissionError):
                job.status = JobState.NEEDS_HUMAN
                job.remediation = "请在已打开的 Chrome 窗口中处理登录态或验证码，然后恢复执行。"
                return JobStatus(job_id=job_id, status=JobState.NEEDS_HUMAN, progress=0.0,
                                 message=str(exc), metadata={"remediation": job.remediation})
            job.status = JobState.FAILED
            job.error = str(exc)
            return JobStatus(job_id=job_id, status=JobState.FAILED, progress=1.0,
                             message=str(exc), metadata=dict(job.metadata))

        job.status = JobState.DONE
        return JobStatus(job_id=job_id, status=JobState.DONE, progress=1.0,
                         message=job.final_message or "completed", metadata=dict(job.metadata))
