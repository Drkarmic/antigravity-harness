# 插件侧接入 usage：Antigravity 里问额度就能直接查（2026-11-29 09:00）

> 历史报告。2026-11-30 起 `python -m harness.usage` 默认改为读取 Antigravity
> 本地凭据、直连 Cloud Code 额度接口（零模型对话），不再依赖 Chrome CDP；
> 当前实现与真实输出见 [`ANTIGRAVITY_USAGE_REPORT.md`](./ANTIGRAVITY_USAGE_REPORT.md)。
> 下文保留为旧 CDP 路径的记录，旧路径仍可用 `--source gemini` 显式调用。

环境：`D:\dsh\harness`，`agy.exe` 位于
`C:\Users\26440\AppData\Local\agy\bin\agy.exe`，Chrome 已用
`--remote-debugging-port=9222` 登录 Pro 账号。下面所有数字都是本轮真实运行结果，
没有补写、换算或取整。

## 结论

- 插件从 **1.1.0（1 skill）** 升到 **1.2.0（2 skills：harness + usage）**，
  `agy plugin validate --strict` 通过，`agy plugin install` 一次成功，
  `agy plugin list` 显示 `enabled, 1.2.0, Components: 2 skills`。
- 新增 `skills/usage/SKILL.md`：自然语言问额度时只跑
  `python -m harness.usage`，并把 stdout 原样贴出。
- 在 `harness/SKILL.md` 里加了“额度问题不是编排任务”一节：问额度时**不要**启动
  orchestrator（否则会消耗正在查询的额度），改走 usage 查询。
- `agy -p "看下我现在额度还剩多少"` 与 `agy -p "notebook 用量多少"` 均真实触发，
  两次都调用了 `python -m harness.usage`（有会话 transcript 的 `run_command`
  与任务日志为证），输出 30% / 24% / NotebookLM 0%。
- `=== 调用 Gemini ===` 原文搬运规则**原本就已经写在插件侧**（SKILL.md、README、
  reference 三处），本轮逐条复核并在 README 里补充了 usage 的同款“原样输出”约束；
  harness skill 该节未改动，安装副本与源文件哈希一致。

## 1. 改动文件

| 文件 | 改动 |
| :--- | :--- |
| `antigravity-plugin/skills/usage/SKILL.md` | 新增。触发描述 + 唯一命令 + 原样输出契约 + 失败处理 |
| `antigravity-plugin/skills/harness/SKILL.md` | 新增“Quota questions are not a harness run”一节；`Do not run it for` 列表加入额度问题 |
| `antigravity-plugin/plugin.json` | 版本 1.1.0 → 1.2.0；description 增加额度查询；keywords 加 `usage`/`quota`/`notebooklm`；suggestedPrompts 首条改为额度问法（4 条会触发 strict 警告，已压到 3 条） |
| `antigravity-plugin/README.md` | 布局改为 2 skills；新增 usage 用法/命令；输出契约补充 usage 的原样规则 |

`usage` skill 的命令固定为：

```powershell
$env:PYTHONIOENCODING = 'utf-8'
Push-Location 'D:\dsh\harness'
python -m harness.usage
$code = $LASTEXITCODE
Pop-Location
exit $code
```

skill 里明确禁止：把 stdout 压缩成“Gemini 用了 X%”、四舍五入、翻译、重排，
以及把命令失败时的数字编出来。示例块特意使用与真实额度不同的占位数字
（12% / 5% / 0%），并注明“示例不得当作答案粘贴”，避免模型照抄示例冒充实测。

## 2. 触发词覆盖

description 里逐个列了口语说法，覆盖需求中的全部问法：

| 用户说法 | 是否在 description 中 |
| :--- | :--- |
| 看下额度 / 看看额度 / 额度还有多少 | 是 |
| 还剩多少额度 | 是 |
| 用量 / 用量怎么样 / 用量限额 / 查一下用量 | 是 |
| Gemini 用了多少 / Gemini 还剩多少 | 是 |
| notebook 用了多少 / NotebookLM 用了多少 | 是 |
| 超了吗 / 会不会超 | 是（另含 5 小时窗口、本周额度） |

与 harness 的触发面不重叠：harness 仍只认“先规划再落地 / 线上线下分开干 /
`/harness`”这类混合任务。

## 3. validate + install（真实输出）

```text
> agy.exe plugin validate D:\dsh\harness\antigravity-plugin --strict

Validating harness (D:\dsh\harness\antigravity-plugin\plugin.json)

  skills 2 · agents 0 · rules 0 · hooks 0 · mcpServers 0 · sidecars 0

✔ Validation passed

exit=0
```

```text
> agy.exe plugin install D:\dsh\harness\antigravity-plugin

  [ok]    harness
          ✔ skills      : 2 installed (harness, usage)
          Installed to C:\Users\26440\.gemini\config\plugins\harness (replaced existing installation)

INSTALL_EXIT=0
```

```text
> agy.exe plugin list

Installed plugins:
- harness (enabled, 1.2.0)
    Source:     antigravity
    Components: 2 skills
```

安装副本与源文件 SHA256 一致（前 12 位）：

```text
plugin.json                    18AB08F74B0E  match=True
README.md                      CE5A6846EE81  match=True
skills\harness\SKILL.md        9D860EEE7772  match=True
skills\usage\SKILL.md          65AC7453E0DA  match=True
```

> 上一轮记录的 install `rename ... Access is denied` 本轮**没有复现**：两次
> install（1.2.0 初装、改示例数字后重装）都是一次成功，未执行 uninstall。
> 该坑仍属偶发文件占用，遇到时按 README 的 uninstall → install 处理。

## 4. 真实测试 1：看下我现在额度还剩多少

````text
> agy.exe -p "看下我现在额度还剩多少" --dangerously-skip-permissions --print-timeout 300s

正在读取当前 Gemini 与 NotebookLM 的用量数据，请稍候。
当前额度查询结果如下：

```text
在线 Gemini 模型用量：PRO（页面未标注具体模型，只有账户级百分比）
  当前用量（5 小时窗口）：已使用 30% / 重置时间：9:23
  每周限额（一周总用量）：已使用 24% / 重置时间：12月2日7:23
  数据来源：https://gemini.google.com/usage（刚刚更新）
  说明：页面只显示百分比，未显示具体模型名与绝对上限
NotebookLM 用量：Gemini Notebook AI 用量和限额
  当前 Gemini Notebook AI 用量（5 小时窗口）：已使用 0% / 重置时间：9:34
  每周限额（一周总用量）：已使用 0% / 重置时间：12月4日7:34
  数据来源：https://notebook.google.com/（设置 → 用量）
```

=== EXIT=0 ===
````

（外层用四反引号只为嵌套展示；agy 原始回答里只有一个 ```text 块。）

## 5. 真实测试 2：notebook 用量多少

````text
> agy.exe -p "notebook 用量多少" --dangerously-skip-permissions --print-timeout 300s

正在查询当前 Gemini 与 NotebookLM 用量，稍等结果返回。
```text
在线 Gemini 模型用量：PRO（页面未标注具体模型，只有账户级百分比）
  当前用量（5 小时窗口）：已使用 30% / 重置时间：9:23
  每周限额（一周总用量）：已使用 24% / 重置时间：12月2日7:23
  数据来源：https://gemini.google.com/usage（刚刚更新）
  说明：页面只显示百分比，未显示具体模型名与绝对上限
NotebookLM 用量：Gemini Notebook AI 用量和限额
  当前 Gemini Notebook AI 用量（5 小时窗口）：已使用 0% / 重置时间：9:34
  每周限额（一周总用量）：已使用 0% / 重置时间：12月4日7:34
  数据来源：https://notebook.google.com/（设置 → 用量）
```

=== EXIT=0 ===
````

第二条问的是 notebook，命令仍一次返回 Gemini + NotebookLM 两段（`usage` 模块本身
就是这样输出，NotebookLM 段完整包含在内）。如果需要只查 NotebookLM，
模块没有对应开关；skill 未擅自裁剪输出。

## 6. 不是模型自己编的：会话证据

两次 `agy -p` 是独立进程，但都能在 agy 会话目录里查到“加载 skill → 调用命令 →
拿到输出”的完整链路。

测试 1（conversation `aa2a4680-...`）：

```text
{"step_index":2,"source":"MODEL",...,"content":"...Showing lines 1-91 of 91\n1: ---\n2: name: usage\n3: description: >-\n..."}

{"step_index":3,"source":"MODEL","type":"PLANNER_RESPONSE",...,"tool_calls":[
  {"name":"run_command","args":{"CommandLine":"\"$env:PYTHONIOENCODING = 'utf-8';
   Push-Location 'D:\\\\dsh\\\\harness'; python -m harness.usage; $code = $LASTEXITCODE;
   Pop-Location; exit $code\"","toolSummary":"\"Rea..."}}]}
```

`tasks/task-4.log` 与 `steps/4/output.txt` 保存了命令的原始 stdout：

```text
Command exited with code 0.

Command output:
在线 Gemini 模型用量：PRO（页面未标注具体模型，只有账户级百分比）
  当前用量（5 小时窗口）：已使用 30% / 重置时间：9:23
  每周限额（一周总用量）：已使用 24% / 重置时间：12月2日7:23
  数据来源：https://gemini.google.com/usage（刚刚更新）
  说明：页面只显示百分比，未显示具体模型名与绝对上限
NotebookLM 用量：Gemini Notebook AI 用量和限额
...
```

测试 2（conversation `ced6d08f-...`）同样：

```text
{"step_index":3,...,"tool_calls":[{"name":"run_command","args":{"CommandLine":
 "\"$env:PYTHONIOENCODING = 'utf-8'; Push-Location 'D:\\\\dsh\\\\harness';
 python -m harness.usage; $code = $LASTEXITCODE; Pop-Location; exit $code\"",
 "toolSummary":"\"Check Gemini and Notebook usage\""}}]}
```

两次输出数字相同，是因为两次查询之间没有发生任何 Gemini 调用，额度快照没变；
上面的 `run_command` 与 `Command exited with code 0` 证明数字来自命令，而不是
agent 复述上下文。skill 示例块已改成不同的占位数字，进一步排除“照抄示例”的可能。

## 7. 独立对照：直接运行 `python -m harness.usage`

同一时段在 agent 之外直接跑：

```text
> python -m harness.usage

在线 Gemini 模型用量：PRO（页面未标注具体模型，只有账户级百分比）
  当前用量（5 小时窗口）：已使用 30% / 重置时间：9:23
  每周限额（一周总用量）：已使用 24% / 重置时间：12月2日7:23
  数据来源：https://gemini.google.com/usage（刚刚更新）
  说明：页面只显示百分比，未显示具体模型名与绝对上限
NotebookLM 用量：Gemini Notebook AI 用量和限额
  当前 Gemini Notebook AI 用量（5 小时窗口）：已使用 0% / 重置时间：9:34
  每周限额（一周总用量）：已使用 0% / 重置时间：12月4日7:34
  数据来源：https://notebook.google.com/（设置 → 用量）

exit=0
```

与 agy 两次回答逐字一致（含“刚刚更新”、重置时间、`说明：`那一行）。

## 8. 复核：`=== 调用 Gemini ===` 原文搬运规则

**结论：原本就有，不需要新增；本轮确认源文件与 1.2.0 安装副本都带这段。**
`skills/harness/SKILL.md` 的 “Gemini raw output is mandatory and verbatim” 节原文：

```text
### Gemini raw output is mandatory and verbatim

The orchestrator prints one block per Gemini node in exactly this shape:

=== 调用 Gemini ===
<the Gemini answer exactly as returned, with no edits>
===

In Antigravity you must copy each block verbatim into your reply:

- Do not summarize, rewrite, translate, reorder, shorten, "clean up",
  reformat, or merge the block with your own text.
- Do not replace the block with "Gemini 说……" or a paraphrase. The user
  wants the original text, not the agent's retelling.
```

同一规则还写在：

- `skills/harness/references/orchestrator-internals.md`（`[GEMINI RAW OUTPUTS]` 一节：
  聊天截断时回读 raw path，绝不改写）；
- 插件根 `README.md` 的 Output contract（本轮重写 README 时保留并写明了
  “byte-for-byte -- never as its own summary”）。

本轮为 usage 增加了**同款约束**：stdout 逐字贴、不得压成一句话、失败不得编数字，
防止 agent 把“原文搬运”只理解成 Gemini 规划块而顺手总结额度数字。

## 9. 已知边界

1. 需要本机 Chrome 的 CDP 9222 且已登录；连不上时命令 exit 1 并打印
   `无法连接本机 Chrome CDP (...)`, agent 按 skill 要求原样贴报错。
2. 页面只给百分比，没有绝对上限；`超了吗` 只能按百分比回答（30% 即未超），
   skill 明确要求先贴原文再说明这一点。
3. NotebookLM 走“设置 → 用量”菜单，菜单改版时会带 stage（`settings_button` /
   `menu_item` / `dialog`）报错，不会静默给旧值。
4. `agy plugin install` 偶发 `Access is denied` 属于 Windows 文件占用，本轮未复现，
   处理方式不变：先 uninstall 再 install。
