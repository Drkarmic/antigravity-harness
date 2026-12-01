---
name: usage
description: >-
  Check how much Antigravity quota is left by reading the local Antigravity
  OAuth credential (zero model calls), and show the result verbatim. Load this
  whenever the user asks about quota or usage in natural language, including:
  "看看额度", "看下额度", "还剩多少额度", "额度还有多少", "用量怎么样",
  "用量限额", "查一下用量", "Gemini 用了多少", "Gemini 还剩多少", "Claude 还剩多少",
  "GPT 还剩多少", "5 小时窗口还剩多少", "本周额度", "超了吗", "会不会超".
  The action is always one command: `python -m harness.usage`. Use it only for
  reading the current quota snapshot; do not use it for editing quotas, for
  questions about how quota policies work, or for unrelated file work.
---

# Usage: read the current Antigravity quota (zero token)

The user wants the real numbers, not an estimate. One command produces them,
and its stdout is what you show.

## The command

Always this (any phrasing maps to the same command):

```powershell
$env:PYTHONIOENCODING = 'utf-8'
python -m harness.usage
```

Notes:

- The `harness` package must be installed once with
  `pip install -e <path to the antigravity-harness repo>`; after that the
  command works from any directory. If it fails with
  `No module named harness`, report exactly that and give the user the install
  command; do not guess where the repo lives.
- It reads the local Windows credential `gemini:antigravity`, refreshes the
  OAuth access token locally when needed, then calls
  `v1internal:retrieveUserQuotaSummary` on
  `https://daily-cloudcode-pa.googleapis.com`. That is the same data source as
  Antigravity's own **View Usage** panel (model groups + weekly/5h buckets).
- **Zero token cost:** it never calls `generateContent`,
  `streamGenerateContent`, `countTokens`, or any chat endpoint. It only reads
  quota. It does **not** open Chrome, does **not** use CDP `:9222`, and does
  **not** start the orchestrator.
- The OAuth access token, refresh token and client secret are never printed or
  written to logs. If a call fails, only the endpoint, HTTP status and Google's
  error message are shown.
- Options are for debugging only; do not add them unless the user asks:
  `--json` (machine-readable), `--source gemini` (old Chrome CDP path),
  `--source all`, `--timeout 60`, `--endpoint <url>`,
  `--credential-target <name>`.

## What the output looks like

```text
Antigravity 用量（本地凭据直连，零模型对话）
  账户：mi***@gmail.com
  查询时间：2026-11-30 09:45:00 UTC
  Gemini Models：13% left / resets in 3d 1h；5h limit 100% left / resets in 4h 55m
    Weekly Limit Remaining（weekly）：剩余 13%（13.26%）/ 已用 87% / 重置：2026-12-03 19:18:41 CST（3天1小时后）
    Five Hour Limit Remaining（5h）：剩余 100% / 已用 0% / 重置：2026-11-30 22:42:46 CST（4小时55分钟后）
    Models within this group: Gemini 3.8 Flash
    Weekly Limit Remaining 说明：You have used some of your weekly limit, it will fully refresh in 3 days, 1 hour.
  Claude and GPT Models：0% left / resets in 3d 2h；5h limit 100% left / resets in 4h 55m (disabled)
    Weekly Limit Remaining（weekly）：剩余 0% / 已用 100% / 重置：2026-12-03 20:22:13 CST（3天2小时后）
    Five Hour Limit Remaining（5h）：剩余 100% / 已用 0% / 重置：2026-11-30 22:42:46 CST（4小时55分钟后）/ disabled（当前不适用）
    Models within this group: Claude Sonnet 4.6, Claude Opus 4.6, GPT-OSS 120B
    Weekly Limit Remaining 说明：You have hit your weekly limit, it refreshes in 3 days, 2 hours. ...
  数据来源：https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary（Antigravity 本地登录凭据）
  说明：数据来自 Antigravity 本地登录凭据，只读额度接口，未发起任何模型对话。
```

This block is only an illustration of the shape. Never paste it as an answer:
every run must come from the command above, and the percentages/reset times in
your reply must be the ones that run printed.

## What to return

Paste the command's stdout **byte-for-byte**, in a code block:

- Do **not** summarize it into "Gemini 还剩 13%，Claude 0%". The model-group
  names, the weekly/5h labels, the reset countdowns, the `disabled` marker and
  the `说明：` lines are all part of the answer.
- Do **not** round, convert, translate, reorder or merge lines, and do not add
  numbers the command did not print.
- You may add at most one short sentence before the block (for example naming
  the capture time), but never in place of the block.
- If the user asked "超了吗" / "会不会超", still paste the block first, then say
  plainly what the `remaining percent` was: 0% means the weekly bucket is
  exhausted; a disabled 5h bucket means the 5-hour limit does not currently
  apply.

## When it fails

The command exits 1 and prints the exact blocker (for example
`读不到 Windows 凭据管理器里的 gemini:antigravity`, `刷新 Antigravity OAuth
token 失败`, or an HTTP status from `retrieveUserQuotaSummary`). Return:

- the failing command and the exit code,
- the command's full stdout/stderr, unedited,
- the suggested fix only if the output itself gives one (start and log in to
  Antigravity desktop; retry once).

Never invent or "fill in" percentages when the command fails, and never fall
back to a mock value. If the user explicitly asks for the old Gemini web /
NotebookLM quota, use `python -m harness.usage --source gemini` and say that
this legacy path needs the logged-in Chrome on CDP `:9222`.
