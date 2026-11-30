# Harness Orchestrator plugin for Antigravity CLI

This is a **native Antigravity plugin** (not a Claude Code plugin): agy loads
`plugin.json` at the plugin root plus `skills/`. It has no `commands/` support --
`/harness` is the `harness` skill, `usage` is its own skill (both also
auto-trigger on natural language). `agy plugin install` confirmed the
conversion/loading behaviour (see the report in the parent repo).

## Layout

```text
antigravity-plugin/
  plugin.json
  assets/logo.svg
  skills/harness/SKILL.md                        # /harness + auto-trigger: online/offline split
  skills/harness/references/orchestrator-internals.md  # reference only, not a skill
  skills/usage/SKILL.md                          # quota lookup + auto-trigger
```

There are exactly **two skills, with disjoint jobs**:

- `harness` -- splits one mixed request into online planning + local execution.
- `usage` -- read-only Antigravity quota snapshot (`python -m harness.usage`,
  zero model calls, no Chrome/CDP).

They do not compete for the same phrasings: `harness` loads on "让 Gemini 先规划"
/ "线上线下分开干" / `/harness`; `usage` loads on "看下额度" / "还剩多少额度" /
"用量怎么样" / "Gemini 用了多少" / "notebook 用了多少" / "超了吗". A quota
question must **not** start the orchestrator, because that would spend the quota
being asked about; `harness/SKILL.md` says so explicitly and points at `usage`.

## Install

```powershell
agy plugin install D:\dsh\harness\antigravity-plugin
agy plugin list
```

## Upgrading

If `agy plugin install` fails with `Access is denied` while moving the existing
`...\.gemini\config\plugins\harness` aside (the running Antigravity desktop app
keeps a handle on it), uninstall first and then install:

```powershell
agy plugin uninstall harness
agy plugin install D:\dsh\harness\antigravity-plugin
```

## Use

Quota, plain language (the numbers are whatever the page shows at that moment):

```powershell
agy -p "看下我现在额度还剩多少" --dangerously-skip-permissions
agy -p "notebook 用量多少" --dangerously-skip-permissions
```

Either the slash entry:

```powershell
agy -p "/harness 在 D:\dsh\harness\harness_workspace\plugin_e2e 创建 proof.txt，内容为 harness-plugin-ok，然后读取验证。" --dangerously-skip-permissions
```

or plain language, no slash:

```powershell
agy -p "让 Gemini 先规划一下，需要改文件的交给本地执行，帮我看看这个目录有什么" --dangerously-skip-permissions
```

The `harness` skill captures the current workspace, then runs from
`D:\dsh\harness`:

```powershell
python -m harness.orchestrator --mode real --request "<one sentence>" --workdir "<workspace>"
```

The `usage` skill runs the same module as a plain read-only query, from
`D:\dsh\harness`:

```powershell
python -m harness.usage
```

It reads the local Windows credential `gemini:antigravity`, refreshes the OAuth
access token locally when needed, and calls Antigravity's own quota endpoint
(`v1internal:retrieveUserQuotaSummary`) on
`https://daily-cloudcode-pa.googleapis.com`. That returns the same model groups
and weekly/5h buckets as the app's **View Usage** panel. It never calls
`generateContent` / `streamGenerateContent` / `countTokens`, never opens Chrome
and never uses CDP `:9222`, so the query itself consumes **zero model tokens**.
OAuth tokens and the client secret are never printed or logged. On failure it
exits 1 with the exact blocker instead of inventing numbers.

The old Chrome-CDP path is still available explicitly:

```powershell
python -m harness.usage --source gemini   # Gemini /usage + NotebookLM, needs CDP :9222
python -m harness.usage --source all      # Antigravity local + legacy CDP
```

## Output contract

- Routing is **web-Gemini first**: `offline` is only allowed for a real local
  deployment, file change, local test run, or local command, and each offline
  task must carry `why_offline`.
- Gemini calls default to **Task mode** (`task_mode: true`): the adapter's
  page-assisted path clicks the `任务` segment and verifies the captured request
  before returning (`mode: page+task`, field 50=40, field 84=1).
- The CLI prints every Gemini node's untouched answer as:

  ```text
  === 调用 Gemini ===
  <raw answer, unchanged>
  ===
  ```

  The same bytes are saved under `.../artifacts/<key>__raw` and listed in the
  report's `gemini_raw_outputs`. `skills/harness/SKILL.md` has a dedicated
  section, "Gemini raw output is mandatory and verbatim", which requires the
  Antigravity agent to paste these blocks byte-for-byte -- never as its own
  summary, translation or "Gemini 说……" paraphrase. The reference file repeats
  the rule, including re-reading the raw path when chat truncated the block.
- `usage` has the same verbatim rule for its stdout: the model-group names,
  remaining percentages, reset countdowns, the weekly/5h labels, the
  `disabled` marker and the `说明：` caveats are copied as printed, never
  rounded, merged or replaced by a one-line summary.

## Lifecycle

```powershell
agy plugin disable harness
agy plugin enable harness
agy plugin uninstall harness
```
