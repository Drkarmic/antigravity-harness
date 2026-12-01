---
name: harness
description: >-
  Split a mixed online+offline task between two engines: let Gemini (the
  Antigravity web planner) research and plan online, then let local
  Antigravity CLI workers execute the offline file/code changes, and return the
  route plan, execution log, final summary and run report. Load this whenever
  the user says, in natural language, things like "让 Gemini 先规划，然后本地执行",
  "线上线下的活分开干", "先规划再落地", "帮我拆任务，一部分线上查/规划，一部分
  本地改代码/建文件", "先在线上查一下，再本地动手", "让 Gemini 和 Antigravity
  接力", "跑一下 harness / 编排器", or asks to run the harness orchestrator.
  Also load for the explicit /harness slash entry. Use it when one request
  clearly has both an online research/planning part and a local edit/execute
  part; do not use it for a single trivial local edit, a pure web lookup, or a
  question that needs no local execution.
---

# Harness: Gemini plans online, local Antigravity executes

One request in, split into online and offline work, executed by the harness
orchestrator, with a durable run report.

## The user's request

The request is:

$ARGUMENTS

If that block is empty -- or is still literally `$ARGUMENTS`, which is what
happens when this skill is auto-loaded by a natural-language match instead of
typed as `/harness ...` -- use the user's latest message as the request. If the
latest message only asks what the harness is or how it works, explain it from
`references/orchestrator-internals.md` and do not start a run.

**Explicit-slash rule:** if the user's message starts with `/harness` (or the
harness reports that this skill was invoked as a slash command), it is an
explicit order: always run the orchestrator, even for a small or read-only task.
The "do not run" list below applies only to the automatic natural-language
path, never to `/harness`.

## Decide whether to run (the auto-trigger path)

Run the orchestrator when the request clearly contains **both**:

1. **online work** -- research, docs/requirements lookup, comparisons, or
   planning that benefits from Gemini's web access; and
2. **offline work** -- creating or editing files, running commands, or changing
   code in this workspace.

Phrasings that should make you load this skill and run it:

- 让 Gemini 先规划一下 / 先规划再落地 / 先出方案再动手
- 线上线下的活分开干 / 线上做研究，本地做执行
- 帮我拆任务：一部分线上查，一部分本地改代码
- 先在线上查一下要求，再本地建个文件 / 改一下代码
- 能线上做的线上做，要动手的本地做
- 用 harness 跑一下 / 让编排器来 / 让 Gemini 和 Antigravity 接力

Do **not** run it for: a one-file edit you can do directly, a pure web search,
a pure explanation, a quota/usage question (see the next section), or when the
user says the workspace must not change or explicitly says "不用 harness". If
the request is mixed but vague, run it -- the user installed this plugin for
exactly that split.

## Quota questions are not a harness run

If the message only asks about remaining quota or usage -- "看下额度",
"还剩多少额度", "用量怎么样", "用量限额", "Gemini 用了多少", "notebook 用了多少",
"超了吗" -- do **not** start the orchestrator: it would spend the very quota
being asked about. Run the read-only usage query instead; it reads the local
Antigravity OAuth credential and calls the quota endpoint only (zero model
calls), and its stdout is shown verbatim:

```powershell
$env:PYTHONIOENCODING = 'utf-8'
python -m harness.usage
```

The `usage` skill in this same plugin documents the full output contract
(including `--json`, `--source gemini`, `--source all`) and the failure
handling; follow it. Do not turn percentages into a summary or an estimate.

**No pre-flight interrogation.** When the message already expresses the intent
to split work online/offline (for example "帮我拆一下这个需求，能线上做的线上做，要动手的本地做"),
start the run instead of asking what "这个需求" means. The user's own message is
the requirement: pass it as the one-sentence request and let the online planning
step handle the missing detail. Asking a clarifying question first is only
correct when the user sent a bare `/harness` with no task at all.

## What to do

1. Capture the current workspace directory and the request as **one sentence**
   (compress a long message, keeping the goal, constraints and target paths;
   if a short message like "帮我拆一下这个需求" only makes sense with recent
   context, fold that context into the sentence).
2. Run the real orchestrator. Do **not** change
   `--mode real`.

PowerShell (quote the request; use single quotes if it contains double quotes):

```powershell
$env:PYTHONIOENCODING = 'utf-8'
$request = @'
<the user's request>
'@
$workdir = (Get-Location).Path
python -m harness.orchestrator --mode real --request $request.Trim() --workdir $workdir
```

Notes:

- The `harness` package must be installed with
  `pip install -e <path to the antigravity-harness repo>`. If the command fails
  with `No module named harness`, report that and give the install command.
- Config is picked in this order: `--config`, `$env:HARNESS_CONFIG`,
  `configs/local_config.json`, `configs/pro_config.json` (all relative to the
  repo). Add `--config <path>` only if the user asks for a different profile.
- Real mode needs `cooper.py`, which is not shipped with the repo. If the run
  stops with "real 模式需要 cooper.py", report that message as-is.
- Real mode can take several minutes (Gemini planning + serial Antigravity
  execution). Run it in the background and poll the log if your command timeout
  is under 15 minutes. Do not silently downgrade to `--mode mock`.
- If real mode fails before any model call (for example the Gemini CDP endpoint
  or `cooper.py` is unavailable), report the exact error. Only if the user asks
  for a wiring check, run `--mode mock` and label the output as mock.

## What to return

Quote, do not paraphrase:

- the `[ROUTE PLAN]` block (online / offline task counts),
- each `[EXECUTION]` line,
- **every `=== 调用 Gemini ===` block, byte-for-byte** (see below),
- the `[FINAL SUMMARY]` text,
- the `[REPORT]` path and the `[DONE] status=... elapsed=...` line.

### Gemini raw output is mandatory and verbatim

The orchestrator prints one block per Gemini node in exactly this shape:

```text
=== 调用 Gemini ===
<the Gemini answer exactly as returned, with no edits>
===
```

In Antigravity you must copy each block **verbatim** into your reply:

- Do **not** summarize, rewrite, translate, reorder, shorten, "clean up",
  reformat, or merge the block with your own text.
- Do **not** replace the block with "Gemini 说……" or a paraphrase. The user
  wants the original text, not the agent's retelling.
- The surrounding `[ROUTE PLAN]` / `[FINAL SUMMARY]` sections are separate; they
  never substitute for a raw block.
- If the CLI printed several blocks, paste all of them in the same order. If it
  printed none, say so explicitly; never invent one.
- If you ran the orchestrator in the background and only kept the tail, read the
  full log first; the blocks are printed before `[FINAL SUMMARY]`. The raw files
  under `gemini_raw_outputs[].path` are the source of truth if the log was
  truncated.
- The block paths are in `[REPORT]` under `gemini_raw_outputs[].path` if you need
  to re-read a file; do not edit those files.

If the process exits non-zero, return the failing command, exit code, and the
last ~40 lines of output. Never claim the run succeeded when `[DONE]` is missing
or its status is not `completed`.

Deep detail (DAG shape, every CLI flag, report fields, failure handling) is in
`references/orchestrator-internals.md`; read it when you need to interpret a
report or debug a failed node.
