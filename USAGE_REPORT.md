# 用量查询 + 路由负例实测（2026-11-29 08:50）

环境：`D:\dsh\harness`，Chrome 158 已用 `--remote-debugging-port=9222` 启动并登录 Pro 账号；
`gemini.google.com/usage` 与 `notebook.google.com` 均可直接访问。所有数字均为本轮真实抓取，
未做任何补写或换算。

> 额度是时间点快照，会随使用变化：文中数据抓于 08:50；之后复跑同一命令，Gemini 当前周期
> 从 29% 涨到 30%（多次真实 Gemini 调用所致），每周限额与重置时间不变。复跑以当时输出为准。

---

## 1. 实现：`python -m harness.usage`

新增 `harness/usage.py`，走 CDP 读已登录页面的 DOM，而不是复刻内部 API：

- Gemini：复用或新开 `https://gemini.google.com/usage`，等 `[data-testid="current-usage"]` /
  `[data-testid="weekly-usage"]` 渲染完成后取文本；抓完自动关闭自己开的标签页。
- NotebookLM：现重定向到 `https://notebook.google.com/`（Gemini Notebook），点左下“设置”→“用量”，
  读取“Gemini Notebook AI 用量和限额”弹窗后关闭。
- 解析层是纯函数（`parse_gemini_usage` / `parse_notebooklm_usage`），可离线单测；
  整页文本、单卡片文本、英文页面三种输入都覆盖。
- 退出码：Gemini 抓成功为 0，失败为 1，并把卡点原文打到 stdout，不伪造数字。

入口（等价）：

```bash
python -m harness.usage
python -m harness.usage --json
python -m harness.usage --no-notebooklm
python -m harness.orchestrator --usage
```

---

## 2. Gemini 网页端：真实输出（原样）

命令：`python -m harness.usage`（08:50:00，`usage_last_run.log`）

```text
在线 Gemini 模型用量：PRO（页面未标注具体模型，只有账户级百分比）
  当前用量（5 小时窗口）：已使用 29% / 重置时间：9:23
  每周限额（一周总用量）：已使用 24% / 重置时间：12月2日7:23
  数据来源：https://gemini.google.com/usage（刚刚更新）
  说明：页面只显示百分比，未显示具体模型名与绝对上限
```

页面原文（`data-testid` 卡片）：

```text
当前用量  info  已使用 29%  重置时间：9:23
每周限额  重置时间：12月2日7:23  已使用 24%
刚刚更新
PRO
```

### 抓到了什么

| 字段 | 是否抓到 | 来源 |
| :--- | :--- | :--- |
| 方案名 `PRO` | 是 | 页面标题 `用量限额` 旁的徽标 |
| 当前周期已用百分比 | 是（29%） | `[data-testid="current-usage"]` |
| 当前周期重置时间 | 是（9:23） | 同上 |
| 每周限额已用百分比 | 是（24%） | `[data-testid="weekly-usage"]` |
| 每周重置时间 | 是（12月2日7:23） | 同上 |
| 数据更新时间 | 是（“刚刚更新” / “N 分钟前更新”） | `[data-testid="usage-updated"]` |
| 具体模型名 | **没有** | 页面不显示，只有账户级百分比 |
| 绝对已用量/上限（如 123/500 次） | **没有** | 页面只渲染百分比与进度条宽度 |

### 为什么没有绝对数字

实测把 `usage` 页的 RPC（`data/batchexecute` 的 `ESY5D`、`otAQ7b`、`MaZiqc` 等共 15 个响应）
全部落盘检查，返回值里没有 `percent` / `used` / `limit` 这类可读额度字段；页面的
`UsagePageSurface` 只把这些数据渲染成百分比和进度条宽度。内部 GraphQL 查询
（`usage:0`，带 querySignature）没有暴露可直接复用的鉴权与签名。因此**不猜、不换算**，
输出里明确标注“页面未标注具体模型，只有账户级百分比”。

---

## 3. NotebookLM：真实输出（原样）

同一命令的第二段：

```text
NotebookLM 用量：Gemini Notebook AI 用量和限额
  当前 Gemini Notebook AI 用量（5 小时窗口）：已使用 0% / 重置时间：9:34
  每周限额（一周总用量）：已使用 0% / 重置时间：12月4日7:34
  数据来源：https://notebook.google.com/（设置 → 用量）
```

抓取路径（实测）：`设置`（左下齿轮）→ 菜单最后一项 `用量` → 弹出
“Gemini Notebook AI 用量和限额”。弹窗原文：

```text
方案的用量限额决定您在一段时间内可享受的 Gemini Notebook 用量。这仅代表您对
Gemini Notebook 的使用情况，不代表其他产品。……

当前 Gemini Notebook AI 用量
已使用 0%
重置时间：9:34
每周限额
已使用 0%
重置时间：12月4日7:34
```

注意：`notebooklm.google.com` 现在 302 到 `notebook.google.com`，产品名显示为
“Gemini Notebook”，但额度口径仍是 NotebookLM AI 用量。绝对上限同样没有暴露，只有百分比。

---

## 4. 路由负例：真需要本地的请求

命令（`--mode real`，工作目录 `harness_workspace\negtest`）：

```powershell
python -m harness.orchestrator --mode real `
  --request "在 D:\dsh\harness\harness_workspace\negtest 建个 a.txt 写 123 然后读回来" `
  --workdir "D:\dsh\harness\harness_workspace\negtest" `
  --run-id negtest_20261129_1
```

结果：`[DONE] status=completed elapsed=92.3s`，退出码 0。

### 路由计划（`route_plan.json`，Gemini 原始 JSON 解析后）

```text
[1/3] 规划完成: online=0 offline=1 raw_chars=946 diagnostics=1
[ROUTE PLAN]
  summary: 该请求要求在本地工作区实际创建文件写入内容并读回，涉及本地文件写入与本地读取副作用，
           因此无需 online 步骤，全部路由至 offline 执行。
  online (0):
  offline (1):
    - f1 cwd=D:\dsh\harness\harness_workspace\negtest
      instruction: 在当前工作目录 ... 创建文件 a.txt 并写入内容 123，然后读取并打印 a.txt 的内容。
      acceptance: 文件 ...\a.txt 存在，文件内容为 123，读取命令退出码为 0 且输出包含 123。
      why_offline: 类别 2：需要在本机目录创建并写入本地文件 a.txt，并读取其实际内容返回。
  parse diagnostics:
    - JSON 不在答案开头/整体，使用 prose_object_2 -> json.loads 提取
```

要点：

- **确实拆出了 offline**：`online=0, offline=1`，没有为了凑分工硬塞线上节点。
- **确实带 `why_offline`**：命中策略里的“类别 2：修改/创建/删除本地文件”，且写明了要读回内容。
- 唯一的 diagnostic 是 JSON 提取层级（Gemini 在 JSON 前写了说明文字），不是“缺 why_offline”。

### 执行与独立验收

```text
[EXECUTION]
  - offline_f1: done (attempts=1) -> ...\artifacts\agy_058b500764_report.md
  - final_summary: done (attempts=1) -> ...\artifacts\gemini_web_a319fad4da.md
[DONE] status=completed elapsed=92.3s
```

Antigravity 执行后，另行独立检查（不引用它的自述）：

```text
exists=True
content=[123]
bytes=3
```

即 `D:\dsh\harness\harness_workspace\negtest\a.txt` 真实存在，内容为 `123`（3 字节）。

---

## 5. 测试

```text
python -m pytest tests -q
35 passed, 1 skipped
```

- 新增 `tests/test_usage.py`：中文真实页面文本、单卡片文本、英文页面、百分比/重置时间解析、
  相对更新时间、缺数据报错、两种格式化输出，共 10 个用例。
- 跳过项是 `LiveUsageTest`，默认不连真浏览器；`HARNESS_CDP_LIVE=1` 时才跑真实 CDP 查询。
- 既有 router / orchestrator / harness / gemini_cooper 测试全部仍通过。

---

## 6. 已知边界 / 失败姿势

1. **必须能连 CDP 9222 且 Chrome 已登录**。连不上时命令退出码 1，输出
   `无法连接本机 Chrome CDP (...)` 和启动调试端口的命令，不会返回假数据。
2. **页面改版**：选择器基于 `data-testid="current-usage"` / `weekly-usage`，若 Google 改版，
   会报“页面里没有找到‘已使用 N%’”，而不是继续输出旧值。
3. **只有百分比**：Gemini 与 NotebookLM 都拿不到“已用次数/总次数”的绝对上限，也拿不到
   具体模型名。`已用/上限` 只能渲染成 `已使用 N%`，这一点是页面能力上限，不是实现偷懒。
4. **NotebookLM 路径依赖菜单文案**：当前中文菜单项是“用量”；若切换英文界面，代码匹配
   `usage limits`。菜单结构大改时会明确报出停在 `menu_item` / `dialog` 哪一步。
5. **已冻结的旧标签页会兜底**：实测一个后台很久的 `notebook.google.com` 标签页对 CDP
   `Runtime.evaluate` 完全不响应。代码先探活（5s），不应答就另开新标签页，抓完关闭；
   不会在死页面上白等到超时。`/usage` 标签页同样处理。
6. 自动打开的标签页默认关闭；`--keep-tab` 可保留，方便人工复核。

---

## 7. 插件侧接入（2026-11-29 09:00）

`antigravity-plugin` 从 1.1.0 升到 **1.2.0**，新增 `usage` skill：在 Antigravity
里说“看下额度 / 还剩多少额度 / 用量怎么样 / Gemini 用了多少 / notebook 用了多少 /
超了吗”都会直接跑 `python -m harness.usage` 并原样贴出 stdout；`harness` skill
同时加了“额度问题不要启动编排器”的分流说明。`validate --strict` 通过，install
成功，`agy -p` 两句真实测试均触发并返回 30% / 24% / NotebookLM 0%。

完整改动、验证输出、两次 `agy -p` 原始回答、会话 transcript 证据（`run_command`
命令行与任务日志）见 **`USAGE_PLUGIN_REPORT.md`**。
