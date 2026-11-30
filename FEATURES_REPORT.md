# Three requested features — implementation + real evidence

Date: 2026-11-29 (local). All evidence below is from real runs on this machine,
not mocks.

## 1. Router policy: web Gemini first

Changed `harness/router.py::Router.build_prompt` and `build_repair_prompt`.
The policy is now a hard constraint:

- default: **everything stays online**;
- offline is allowed only for a real local side effect: deploy locally, change
  local files, run local tests, or execute a local command;
- giving code / commands / steps / reviews / summaries never triggers offline;
- every offline item must include `why_offline` naming category 1/2/3/4;
- positive and negative examples are in the prompt.

Real proof (run `policy_online_02`, request explicitly says "不要改文件，不要运行命令"):

```text
[ROUTE PLAN]
  summary: 无需本地落地，全部在 online 完成，因为用户仅要求一句话确认任务模式，且明确禁止修改任何文件或运行命令。
  online (1):
    - o1 [gemini] 只回答一句话：确认任务模式。
  offline (0):
```

Real proof (run `policy_local_01`, request explicitly asks to create a file and read it):

```text
  offline (2):
    - f1 cwd=D:\dsh\harness\harness_workspace\policy_test
      why_offline: 类别 2：需要在本机工作目录创建本地文件 policy_local.txt
    - f2 cwd=D:\dsh\harness\harness_workspace\policy_test
      why_offline: 类别 4：需要在本机执行命令读取本地文件并输出内容以完成确认
```

`policy_local.txt` contains `ok`; both offline nodes finished `done`; agy exit
code 0, stdout `ok`.

## 2. Gemini Task mode

Investigation:

- The Gemini web composer has a segmented control `对话 | 任务`; a fresh page
  defaults to `对话` (placeholder "需要我为你做什么？"); `任务` changes the
  placeholder to "有什么任务交给我？/描述任务".
- A real task-mode AID=0 request differs from the chat template only in
  `1.8.5.1.50=40` and `1.8.5.1.84=1` (UUID/prompt fields aside).
- Hand-editing those two fields on the cached chat template is **not enough**:
  the stream returns HTTP 403 `NOT_AVAILABLE_FOR_ACCOUNT`
  ("Gemini isn't available for your account. (1061)"), even though chat mode
  with the same auth still works.
- Therefore `cooper.py` gained a page-assisted `--task` path: it opens the real
  page, clicks `任务`, verifies `aria-pressed=true` / placeholder `描述任务`,
  types, captures the page's real AID=0 body, and replays it. `session.py`
  exposes this as `task_mode=True` and records `task_fields`.
- `GeminiCooperAdapter` now defaults to `task_mode=True`; `configs/pro_config.json`
  has `"task_mode": true`. If the captured request is not task mode, the adapter
  raises instead of silently returning a chat answer.

Real proof (`cooper.py ask ... --task --json`):

```json
{
 "ok": true,
 "mode": "page+task",
 "answer": "STRICT-OK",
 "task_mode": true,
 "task_fields": {"50": 40, "84": 1},
 "task_mode_captured": true
}
```

Real harness proof (`policy_online_03`, every Gemini node):

```text
- mode: `page+task`
- task_mode: `True` fields={'50': 40, '84': 1}
```

Known limitation: Task mode uses the page path, so it needs the logged-in Chrome
CDP tab and does not support `--attach` with `--task`. `cooper.py ask` now
defaults to Task mode too (`--chat` is the explicit legacy opt-out), matching the
harness adapter/config default.

## 3. Raw Gemini output + "调用 Gemini" annotation

Changed:

- `GeminiCooperAdapter` writes the untouched answer to `<job>.raw.md` **as
  bytes** (no text-mode CRLF conversion, no header) and records
  `raw_answer_path`, `raw_answer_sha256`, `raw_answer_chars` in node metadata.
- `UnifiedOrchestrator` copies each raw answer to
  `artifacts/<output_key>__raw`, prints one block per Gemini node:
  `=== 调用 Gemini ===` / raw answer / `===`, and lists the raw paths in
  `orchestration_report.json` under `gemini_raw_outputs`.
- The Antigravity plugin skill (`skills/harness/SKILL.md`) now hard-requires
  verbatim copying of those blocks; the installed plugin copy was updated too.

Real CLI block (`policy_online_03`):

```text
[GEMINI NODE] online_o1 path=...\artifacts\gemini_web_27eb5c1ab4.raw.md sha256=ab7c053a3f62f18e exact=True
=== 调用 Gemini ===
原样输出
===
```

Real byte-level verification:

```text
route_plan      bytes=257  sha_file=True crlf=False header=False
online_o1       bytes=12   sha_file=True crlf=False header=False
final_summary   bytes=1157 sha_file=True crlf=False header=False
staging_bytes_equals_artifact=True
raw_online_text='确认任务模式。'
```

`gemini_raw_outputs` in the report:

```json
[
  {"node_id": "route_plan", "path": "...\\gemini_web_4a04ce24ee.raw.md", "sha256": "...", "chars": 153, "exact": true},
  {"node_id": "online_o1", "path": "...\\gemini_web_27eb5c1ab4.raw.md", "sha256": "...", "chars": 4, "exact": true},
  {"node_id": "final_summary", "path": "...\\gemini_web_64fc249c8e.raw.md", "sha256": "...", "chars": 641, "exact": true}
]
```

## Tests

`python -m unittest discover -s tests` → `Ran 25 tests ... OK` (exit 0).
