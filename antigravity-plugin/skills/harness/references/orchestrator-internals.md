# Harness orchestrator internals (reference only)

The antigravity-harness repo is a Python package (`harness`) plus a CLI. The CLI turns one
sentence into a two-phase DAG:

```text
route_plan (Gemini)
    |
    +--> online o1 --------+
    +--> online o2 --------+--> final_summary (Gemini)
    +--> offline f1 -> f2 -+
         (serial Antigravity chain)
```

## When the harness is a good fit

- The user gives one sentence that mixes research/planning with local edits.
- The task should be split into independent online work and serial local work.
- The user wants a durable run report and artifact paths, not just chat text.

Do not use it for a one-shot edit the current agent can do directly, and do not
use it when the workspace must not be modified.

## How to run it

After `pip install -e <repo>`, from any directory:

```powershell
$env:PYTHONIOENCODING = 'utf-8'
python -m harness.orchestrator --mode real --request '<one sentence>' --workdir '<workspace>'
```

Useful flags:

| Flag | Purpose |
| --- | --- |
| `--mode real` | Gemini web planner + real Antigravity CLI workers |
| `--mode mock` | deterministic adapters; no repo writes (wiring check only) |
| `--config` | alternate JSON config (default: `$HARNESS_CONFIG` > `configs/local_config.json` > `configs/pro_config.json`) |
| `--run-id` | stable run id; artifacts go to `harness_workspace/runs/<id>` |
| `--enable-notebooklm` | also register the NotebookLM MCP adapter |
| `--agy-binary` | override the Antigravity CLI path (or `$HARNESS_AGY_BINARY`; default `agy` on PATH) |
| `--cooper-py` | path to `cooper.py` (or `$HARNESS_COOPER_PY`) |
| `--show-raw` | print Gemini's raw planning answer |

Real-mode prerequisites: the Gemini browser session is reachable on the CDP URL
in the config (`http://127.0.0.1:9222` by default), `cooper.py` is available (it is
not shipped with this repo), and `agy` is runnable. Offline tasks run one at a time in
the planned order and only inside the resolved `--workdir`.

## Reading the result

- `[ROUTE PLAN]` -- Gemini's split; `online` tasks are Gemini/NotebookLM,
  `offline` tasks are Antigravity. Each offline task carries `why_offline`
  naming one of the four allowed local effects.
- `[EXECUTION]` -- one line per DAG node; `done` means the node wrote an
  artifact, `failed`/`blocked` means it did not.
- `[GEMINI RAW OUTPUTS]` -- one `=== 调用 Gemini ===` block per Gemini node,
  containing the untouched answer. The block also has a `[GEMINI NODE]` line
  with the durable raw path and sha256. Re-read that path if the chat truncated
  the block; never rewrite the text.
- `[FINAL SUMMARY]` -- the planner's synthesis; always report its path.
- `[REPORT]` -- JSON with run id, plan, per-node records, `gemini_raw_outputs`
  (node id, raw path, sha256, chars, exact), and elapsed seconds.
- `[DONE]` -- `status=<...> elapsed=<...>`; the exit code is 0 only when the
  execution phase is `completed`, 2 when it did not complete, 1 on error.

Artifacts live under `harness_workspace/runs/<run_id>/artifacts/`. The raw
Gemini answers are copied there as `<output_key>__raw`; the adapter staging dir
still has `<job>.raw.md` with the same bytes. The blackboard is the only handoff
channel between online and offline workers.

## Gemini mode

`GeminiCooperAdapter` defaults to Gemini **Task** mode (`task_mode: true` in
`configs/pro_config.json`). cooper.py's page-assisted path clicks the composer's
`任务` segment, captures the real AID=0 body (field `1.8.5.1.50=40`,
`1.8.5.1.84=1`), and records those fields in the node metadata as
`task_fields`. Chat mode is `task_mode: false` (`mode: pure`); `cooper.py ask`
defaults to task, use `--chat` for the legacy chat path. Task mode needs the
user's logged-in Chrome, like chat mode; it does not support `--attach` with
`--task`.

## Failure handling

1. Read the failing node's `error` from the report JSON before retrying.
2. A circuit breaker stops a node after one consecutive failure; report the
   remediation line instead of retrying blindly.
3. If Gemini cannot produce parseable route JSON, the orchestrator runs one
   repair round; if that also fails, quote both parse errors and the raw answer
   with `--show-raw`.
