# Antigravity harness plugin -- raw evidence

Date: 2026-11-29. Host: Windows, `agy.exe` at
`C:\Users\26440\AppData\Local\agy\bin\agy.exe`.

## Conclusion

- agy plugins are **native**, not Claude Code plugins: the loader reads
  `plugin.json` at the plugin root, or `.antigravity-plugin/plugin.json`, or
  `.gemini-plugin/plugin.json`.
- A native plugin has **no `commands/` directory**. `agy plugin validate`
  reports: `commands: never loaded: plugins have no commands.`
- Claude Code plugins are accepted only by `agy plugin install` / `import`,
  which converts `commands/*.md` into `skills/<plugin>-cmd-<command>/SKILL.md`.
- The `/harness` slash entry is therefore implemented as a skill named
  `harness`. `$ARGUMENTS` substitution in skill bodies was verified live.
- Installed user plugins live in `C:\Users\26440\.gemini\config\plugins\<dir>`.
- `harness` was installed, run end-to-end in `--mode real` (twice), disabled,
  enabled, uninstalled and reinstalled. Final state: installed and enabled.

## 1. CLI format probes (raw)

```text
> agy.exe plugin --help
Usage: agy.exe plugin <command> [arguments]

Commands:
  list [--json]          List installed plugins
  import [source]        Import plugins from gemini or claude
  install <target>       Install a plugin (supports plugin[@marketplace])
  uninstall <name>       Uninstall a plugin
  enable <name>          Enable a plugin
  disable <name>         Disable a plugin
  validate [target] [--strict] [--json]
                         Check a plugin's manifest and files: a directory,
                         a .zip, a URL, or the plugins of a marketplace.json
                         (see validate --help)
  link <mp> <target>     Generate link to a marketplace
  help                   Show this help
```

```text
> agy.exe plugin list
No plugins installed.

> agy.exe plugin list --json
[]
```

Validation of the built-in native plugin:

```text
> agy.exe plugin validate C:\Users\26440\.gemini\antigravity-cli\builtin\plugins\swarm

Validating swarm (C:\Users\26440\.gemini\antigravity-cli\builtin\plugins\swarm\plugin.json)

  ⚠ plugin.json: no version: the plugin marketplace in Antigravity doesn't list a plugin without one. Add a "version", such as "1.0.0"

  skills 0 · agents 0 · rules 0 · hooks 0 · mcpServers 0 · sidecars 1

✔ Validation passed with 1 warning
```

```text
C:\Users\26440\.gemini\antigravity-cli\builtin\plugins\swarm\
  plugin.json
  README.md
  assets\logo.svg
  sidecars\swarm_board\...
```

```json
{
  "name": "swarm",
  "displayName": "Swarm",
  "description": "Unlock the power of agent swarms.",
  "logo": "assets/logo.svg"
}
```

Claude Code plugin, loaded through its `.antigravity-plugin` manifest:

```text
> agy.exe plugin validate ...\superpowers\7.0.2-22f0b463e7a5

Validating superpowers (...\superpowers\7.0.2-22f0b463e7a5\.antigravity-plugin\plugin.json)

  ⚠ AGENTS.md: never loaded: plugins load rules only from rules/. Move it to rules/AGENTS.md
  ⚠ GEMINI.md: never loaded: plugins load rules only from rules/. Move it to rules/GEMINI.md
  ⚠ hooks/hooks.json: never loaded: plugin hooks are read only from hooks.json at the plugin root

  skills 15 · agents 0 · rules 0 · hooks 0 · mcpServers 0 · sidecars 0

✔ Validation passed with 3 warnings
```

```json
{
  "name": "superpowers",
  "displayName": "Superpowers",
  "version": "7.0.2",
  "description": "Make your coding agent a better engineer",
  "logo": "assets/antigravity-logo.png",
  "suggestedPrompts": [
    "I've got an idea for something I'd like to build",
    "Let's figure out why this broke"
  ],
  "category": "Developer Tools",
  "keywords": ["skills", "tdd", "debugging", "collaboration", "best-practices", "workflows"],
  "author": {"name": "Jesse Vincent", "email": "jesse@fsck.com"},
  "homepage": "https://github.com/obra/superpowers",
  "repository": "https://github.com/obra/superpowers",
  "license": "MIT"
}
```

Claude-only plugin is rejected by `validate` but converted by `install`:

```text
> agy.exe plugin validate ...\frontend-design\1.1.1-b5b01ac4f889

  ✗ plugin.json: no plugin.json found at the plugin root or in .antigravity-plugin or .gemini-plugin. This looks like a Claude Code plugin: `plugin install` converts it, but it doesn't load as is

agy.exe : Error: validation failed: 1 error, 0 warnings
```

After `agy plugin import claude`, the converted plugin on disk:

```text
C:\Users\26440\.gemini\config\plugins\feature-dev\
  plugin.json
  .claude-plugin\plugin.json
  agents\code-architect.md
  agents\code-explorer.md
  agents\code-reviewer.md
  skills\feature-dev-cmd-feature-dev\SKILL.md
  README.md, LICENSE, .in_use\...
```

```json
{
  "author": "Anthropic",
  "description": "Comprehensive feature development workflow with specialized agents for codebase exploration, architecture design, and quality review",
  "name": "feature-dev",
  "version": "1.0.1"
}
```

The converted command keeps `$ARGUMENTS` in its body:

```markdown
---
name: feature-dev-cmd-feature-dev
description: Guided feature development with codebase understanding and architecture focus
---

# Feature Development
...
Initial request: $ARGUMENTS
```

Install summary shows the conversion explicitly:

```text
  [ok]    feature-dev
          ✔ agents      : 3 installed (code-architect, code-explorer, code-reviewer)
          ✔ commands    : 1 installed (converted to skills) (feature-dev)
```

Native plugin with a `commands/` directory is warned about, not loaded:

```text
  ⚠ commands: never loaded: plugins have no commands. Make each one a skill in skills/<name>/SKILL.md (`plugin install` converts Claude Code and Gemini CLI commands)
```

Marketplace catalogs found on disk:

```json
// superpowers/.agents/plugins/marketplace.json
{
  "name": "superpowers-dev",
  "interface": {"displayName": "Superpowers Dev"},
  "plugins": [
    {
      "name": "superpowers",
      "source": {"source": "url", "url": "./"},
      "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
      "category": "Developer Tools"
    }
  ]
}
```

```json
// superpowers/.claude-plugin/marketplace.json
{
  "name": "superpowers-dev",
  "description": "Development marketplace for Superpowers core skills library",
  "owner": {"name": "Jesse Vincent", "email": "jesse@fsck.com"},
  "plugins": [
    {
      "name": "superpowers",
      "description": "Core skills library for Claude Code: TDD, debugging, collaboration patterns, and proven techniques",
      "version": "7.0.2",
      "source": "./",
      "author": {"name": "Jesse Vincent", "email": "jesse@fsck.com"}
    }
  ]
}
```

`$ARGUMENTS` substitution in a native skill (probe):

```text
# skills/probe/SKILL.md body
Output exactly the following line and nothing else: ARGS=[$ARGUMENTS]

> agy.exe -p '/probe hello-arg-123'
ARGS=[hello-arg-123]
```

## 2. Plugin artifact

Source: `D:\dsh\harness\antigravity-plugin`

```text
antigravity-plugin\
  plugin.json                          769 bytes
  README.md
  assets\logo.svg
  skills\harness\SKILL.md
  skills\harness-orchestrator\SKILL.md
```

`plugin.json`:

```json
{
  "name": "harness",
  "displayName": "Harness Orchestrator",
  "version": "1.0.0",
  "description": "Run the normalized harness orchestrator from Antigravity: one sentence in, Gemini plans online work, Antigravity executes offline work, and the harness returns a final summary plus a run report.",
  "logo": "assets/logo.svg",
  "suggestedPrompts": [
    "Use harness to add a health-check endpoint and verify it",
    "Orchestrate this task with Gemini planning and Antigravity execution",
    "Run the harness on this repo and summarize what changed"
  ],
  "category": "Developer Tools",
  "keywords": ["orchestrator", "harness", "antigravity", "gemini", "dag", "automation"],
  "author": {"name": "dsh"},
  "license": "MIT"
}
```

`skills/harness/SKILL.md` runs, from `D:\dsh\harness`:

```powershell
python -m harness.orchestrator --mode real --request $request.Trim() --workdir $workdir
```

Full body: `D:\dsh\harness\antigravity-plugin\skills\harness\SKILL.md`.

## 3. Validate and install

```text
> agy.exe plugin validate D:\dsh\harness\antigravity-plugin --strict

Validating harness (D:\dsh\harness\antigravity-plugin\plugin.json)

  skills 2 · agents 0 · rules 0 · hooks 0 · mcpServers 0 · sidecars 0

✔ Validation passed

=== STRICT EXIT: 0 ===
```

```text
> agy.exe plugin install D:\dsh\harness\antigravity-plugin

  [ok]    harness
          ✔ skills      : 2 installed (harness, harness-orchestrator)
          Installed to C:\Users\26440\.gemini\config\plugins\harness

=== EXIT: 0 ===
```

```text
> agy.exe plugin list

Installed plugins:
- harness (enabled, 1.0.0)
    Source:     antigravity
    Components: 2 skills
```

Installed copy: `C:\Users\26440\.gemini\config\plugins\harness` with the same
five files.

## 4. `/harness` end-to-end (real mode)

Bare trigger:

```text
> agy.exe -p '/harness' --print-timeout 120s --dangerously-skip-permissions

请提供你要交给 `/harness` 执行的一句话任务描述（例如：`为某个模块补充单元测试并运行验证`）。收到你的任务后，我将立即调用本地 harness orchestrator 执行。

=== EXIT: 0 ===
```

Run 1 (creation + read-back, 59.3 s):

```text
> agy.exe -p '/harness 在 D:\dsh\harness\harness_workspace\plugin_e2e 创建 proof.txt，内容为 harness-plugin-ok，然后读取验证。' --print-timeout 600s --dangerously-skip-permissions

agy.exe : root agent idle; waiting up to 10m0s for 1 background task(s)
已启动 `/harness` 编排器（`--mode real`），正在等待 Gemini 规划并执行本地任务。任务完成后会汇报结果。
...
[ROUTE PLAN]
  summary: 创建并读取验证本地文件属于本机文件系统操作，无需线上资料检索或额外推理，全部路由至 offline 执行。
  online (0):
  offline (1):
    - f1 cwd=D:\dsh\harness\harness_workspace\plugin_e2e
      instruction: 在工作区 D:\dsh\harness\harness_workspace\plugin_e2e 下创建 proof.txt，写入内容 harness-plugin-ok...
      acceptance: 文件 ...\proof.txt 存在，读取命令退出码为 0，且读取到的内容包含 harness-plugin-ok。
  parse diagnostics:
    - 整段答案经过修复后才可解析（json.loads(repaired)）

[EXECUTION]
  - offline_f1: done (attempts=1) -> ...\runs\unified_real_20261129_030504\artifacts\agy_27af1af091_report.md
  - final_summary: done (attempts=1) -> ...\runs\unified_real_20261129_030504\artifacts\gemini_web_71509666e3.md

[FINAL SUMMARY] path=...\runs\unified_real_20261129_030504\artifacts\gemini_web_71509666e3.md
...
**结论：满足验收标准，已通过。**
* **文件证据**：已创建 ...\proof.txt，精确写入 `harness-plugin-ok`（17 字节，无多余空格或换行）。
...

[REPORT] ...\runs\unified_real_20261129_030504\artifacts\orchestration_report.json
[DONE] status=completed elapsed=59.3s
```

Proof file (17 bytes):

```text
harness-plugin-ok
```

Report JSON:

```text
{'run_id': 'unified_real_20261129_030504', 'phase_plan_status': 'completed',
 'phase_exec_status': 'completed', 'elapsed_sec': 59.3}
{'route_plan': 'done', 'offline_f1': 'done', 'final_summary': 'done'}
```

Run 2 after the final reinstall (read-only, 57.1 s):

```text
> agy.exe -p '/harness 读取 ...\proof.txt 并原样输出内容，不要修改任何文件。' --print-timeout 420s --dangerously-skip-permissions

[ROUTE PLAN]
  summary: 读取本机文件系统中的文件需要访问本地工作区，因此分配给 offline 任务执行，无需 online 任务。
  online (0):
  offline (1):
...
[EXECUTION]
  - offline_f1: done (attempts=1) -> ...\runs\unified_real_20261129_031058\artifacts\agy_fc6d73f6e0_report.md
  - final_summary: done (attempts=1) -> ...\runs\unified_real_20261129_031058\artifacts\gemini_web_a2d89cbe50.md

[REPORT] ...\runs\unified_real_20261129_031058\artifacts\orchestration_report.json
[DONE] status=completed elapsed=57.1s
```

## 5. Lifecycle

Disable:

```text
> agy.exe plugin disable harness
(no output, exit 0)

> agy.exe plugin list | Select-String harness
- harness (disabled, 1.0.0)
    Source:     antigravity
    Components: 2 skills

> config.json plugins
{"harness": {"enabled": false}, "swarm": {"enabled": true}}
```

After the live reload settles, `/harness` is gone:

```text
> agy.exe -p '/harness TEST-DISABLED-777'

The `harness` plugin is currently **disabled**, so `/harness` is not loaded in this session and `TEST-DISABLED-777` was not executed.
```

Enable:

```text
> agy.exe plugin enable harness
(no output, exit 0)

> agy.exe plugin list | Select-String harness
- harness (enabled, 1.0.0)

> agy.exe -p '/harness'
What one-sentence task would you like me to pass to the `/harness` orchestrator?
```

Uninstall:

```text
> agy.exe plugin uninstall harness
Uninstalled plugin "harness"

> Test-Path C:\Users\26440\.gemini\config\plugins\harness
False

> config.json plugins
{"probe-plugin": {"enabled": false}, "swarm": {"enabled": true}}
```

Reinstall:

```text
> agy.exe plugin install D:\dsh\harness\antigravity-plugin
  [ok]    harness
          ✔ skills      : 2 installed (harness, harness-orchestrator)
          Installed to C:\Users\26440\.gemini\config\plugins\harness (replaced existing installation)
```

## 6. Install quirk observed

The first three `agy plugin install` attempts (probe, frontend-design, probe
again) failed with:

```text
Error: failed to copy plugin: installing the plugin to
C:\Users\26440\.gemini\config\plugins\probe-plugin:
rename C:/Users/26440/.gemini/config/plugins/.install-2321140636/plugin
C:/Users/26440/.gemini/config/plugins/probe-plugin: Access is denied.
```

The same error appeared once during `agy plugin import claude`
(`agent-teams`). Retrying later succeeded with no change to the plugin. This
looks like a transient Windows file lock on the `.install-*` staging directory,
not a manifest error; every later install of `harness` succeeded.

## 7. Final state

```text
> agy.exe plugin list --json

[
  {
    "name": "harness",
    "enabled": true,
    "version": "1.0.0",
    "source": "antigravity",
    "path": "C:\\Users\\26440\\.gemini\\config\\plugins\\harness",
    "skills": ["harness", "harness-orchestrator"]
  }
]
```

Probe plugin and the 13 Claude plugins imported during format discovery were
uninstalled; the original `agy plugin list` was empty.
