# Round Report：Deep Research 补完 + Colab Drive 安装

时间：2026-11-29 16:52–17:20（本机时间）
环境：Windows 11，Chrome 158.0.8127.88 以 `--remote-debugging-port=9222` 运行，Gemini 已登录 Pro。
原则：下面每条“通过/失败”都对应真实命令输出或落盘文件；没做到的不写成已完成。

---

## 任务 1：Deep Research 适配器（优先，已完成并真实跑通）

### 1.1 先取回上一轮的报告（真实 DOM）

会话 `app/6b9c0a789615f73a` 在 09:15 已完成。用 CDP 只读探测后确认的真实结构：

| 内容 | 真实选择器 / 节点 |
| :--- | :--- |
| 报告面板 | `deep-research-immersive-panel` |
| 报告正文 | `#extended-response-markdown-content`（备选 `message-content#extended-response-message-content .markdown`） |
| 报告标题 | 正文里的 `h1`；主题标题在 `h2.title-text` |
| 正文结束标记 | `.end-of-report-marker` |
| 已用来源 | `deep-research-source-lists .source-list.used-sources browse-web-item a[href]` |
| 已浏览未用来源 | `.source-list.unused-sources browse-web-item a[href]` |
| 来源条目字段 | `.display-name`（域名）、`.sub-title`（标题）、`href` |
| 行内引用 | `source-footnote sup[data-turn-source-index]`（数字即已用来源序号） |
| 正文里的表格 | `div.horizontal-scroll-wrapper > table` |
| 报告生成中 | `button[aria-label="停止回答"]` |

取回结果（落盘，真实）：

```text
D:\dsh\harness\harness_workspace\dr_real_output\6b9c0a789615f73a_report.md   36,884 bytes
TITLE: Deep Research 的核心用途与实践边界
TOPIC: Deep Research 核心用途概述
BODY: 7030 chars | stop: False | end-marker: True
SOURCES used/unused: 46 / 83
```

正文里的 4 张表已转成 Markdown；行内引用保留为 `[n]`；来源列表按 1..46 编号。

### 1.2 实现进 `DeepResearchCDPAdapter`

文件：`harness/adapters/gemini_cdp.py`

新增/改造：

1. `_CDPSession`：一个任务一条持久 WebSocket，不再每次 eval 重连。
2. **独立新标签页**：`PUT /json/new?about:blank`，任务结束按 `keep_tab_open` 关闭。不会再把用户正在看的研究会话导航走。
3. **a. 进入 DR 模式 + chip 确认**：`上传和工具 → 更多工具 → Deep Research`；确认 `button[aria-label*="Deep Research"]` / `input-companion-chip` 出现，chip 文本写入 `metadata.mode_chip`。
4. **b. 计划确认 + 计划回退**：轮询等 `button[aria-label="开始研究"]` 且 `disabled=False`，点击后**必须看到 `停止回答` 或报告正文出现**才算研究真的启动；最多重试 3 次。等不到按钮时写 `# Deep Research 研究计划（未启动）`，只回退计划文本，绝不冒充报告。
5. **c. 完成判定**：不再固定 sleep。条件为：`停止回答` 消失 **且** 专用报告正文存在 **且** 正文长度连续 `stable_polls=3` 次不变（默认 4s 一次）。计划正文不在专用容器里，因此不会被当报告。
6. **d. 报告提取**：标题、主题、正文（标题/段落/列表/表格/引用）、已用/未用来源，写 `<job>_output.md` + `<job>_report.json`。`drive_export_dir` 只在目录真实存在时才复制，不存在则标 `skipped (Drive dir not mounted)`。

### 1.3 真实端到端验证（含一次失败和修复）

**第一次真实跑（16:55:01，job `deep_research_7504cbc5a6`）——失败，暴露真 bug：**

```text
[+   8.0s] running 0.15 planning | mode_chip=取消选择“Deep Research”
[+  12.0s] running 0.25 researching | report_chars=0 has_stop=True
[+  56.1s] done    1.00 completed: 807 chars, 0 sources
```

产物实际是「研究计划」，不是报告，末尾还带着 `修改方案 开始研究`。根因有两条：

- 计划生成阶段本身也有「停止回答」，旧逻辑把 `has_stop=True` 当成研究已启动；
- 计划生成结束到研究真正启动之间，停止按钮会短暂消失，旧状态选择器又会回退到任意 `.markdown`，于是把 807 字的计划当成了“稳定报告”。

**修复后第二次真实跑（16:57:20，job `deep_research_20f9b7b34e`）——成功：**

```text
[+   8.0s] running 0.15 planning | mode_chip=取消选择“Deep Research”
[+  32.1s] running 0.25 researching | has_stop=True
[+ 661.4s] running 0.85 researching | report_chars=1339 has_stop=False used_sources=28
[+ 677.4s] done    1.00 completed: 1360 chars, 28 sources
FINAL metadata:
  plan_chars=688
  report_chars=1360
  has_stop=false
  has_end_marker=true
  report_title=TCP 三次握手为何必须是三次而非两次
  used_sources=28
  unused_sources=100
  drive_export=skipped (Drive dir not mounted)
```

产物（真实）：

```text
D:\dsh\harness\harness_workspace\dr_live_output\deep_research_20f9b7b34e_output.md   22,924 bytes
D:\dsh\harness\harness_workspace\dr_live_output\deep_research_20f9b7b34e_report.json 41,388 bytes
```

正文 1360 字，含「结论 / 核心理由 / 权威来源」，行内引用 15 处、来源链接 128 个（28 已用 + 100 已浏览）。

### 1.4 离线回归测试

新增 `tests/test_deep_research_cdp.py`，锁住上面两个真实 bug：

```text
$ python -m pytest -q tests\test_deep_research_cdp.py
..                                                                       [100%]
2 passed in 0.44s
```

用例覆盖：
- 计划回退只产出计划、不出现“报告中使用的来源”；
- 必须等专用报告正文稳定 3 次才完成，且 H1 不重复。

说明：全量 `pytest -q` 会挂在本仓库既有的网络/集成用例上（本轮已中止），未作为门禁；新增用例单独跑通。

### 1.5 仍然没做的

- **Drive/Docs 导出**：按本轮要求后置。当前只在本机落 `.md/.json`；`drive_export_dir` 目录不存在时明确跳过。报告里的“分享和导出”按钮未驱动。
- **计划回退的真实浏览器场景**：逻辑已实现并有离线测试，但没有故意制造一次“等不到开始研究”的真实 DR 会话。
- **图片/图表**：只提取文本与表格，未下载报告内图片。

---

## 任务 2：Colab 装 Google Drive（未完成，卡在 UAC）

### 2.1 实际做到哪一步

| 步骤 | 结果 | 证据 |
| :--- | :--- | :--- |
| winget 可用 | 是 | `winget v1.29.380` |
| 源里有 Drive | 是 | `Google.GoogleDrive 134.0.1.0` |
| 本机已装 Drive | 否 | 无 `C:\Program Files\Google\Drive File Stream`、无 `DriveFS`、无 G:/H: |
| 下载安装包 | **成功** | 280,797,848 bytes，hash 校验通过 |
| 静默安装 | **失败（UAC）** | winget 退出码 1；`consent.exe` UAC 框等待，无安装目录 |
| 用户级安装（免管理员） | 不支持 | `winget install --scope user` → `No applicable installer found` |

winget 实际执行的安装参数（来自 winget 日志）：

```text
Installer args: --silent --skip_launch_new --gsuite_shortcuts=false
Starting: C:\Users\26440\AppData\Local\Temp\WinGet\Google.GoogleDrive.134.0.1.0\setup.exe
```

随后卡在 Windows UAC 授权，未进入安装；`winget list --id Google.GoogleDrive --exact` 仍是
`No installed package found`。当前会话不是管理员（`ADMIN=False`，用户 `TELESCOPE\26440`）。

### 2.2 需要主人做的（按顺序）

1. **点 UAC**：屏幕上如有“用户账户控制 / Google Drive Setup”弹窗，点“是”。若弹窗已消失，用**管理员** PowerShell 重跑：
   ```powershell
   winget install --id Google.GoogleDrive --exact --accept-package-agreements --accept-source-agreements
   ```
   或直接右键“以管理员身份运行”官方安装包：
   `https://dl.google.com/release2/drive-file-stream/acntgjfhxz7igs6ef3bcjc565iua_134.0.1.0/setup.exe`
2. **登录（必须人工）**：安装完成后从开始菜单启动 “Google Drive”，用 Pro 账号登录并在浏览器完成 OAuth。这一步无法由脚本代替。
3. **确认挂载**：登录后运行
   ```powershell
   Get-PSDrive -PSProvider FileSystem
   Test-Path 'G:\My Drive'
   ```
   默认盘符通常是 `G:`；若不是，以实际盘符为准。
4. **把队列指到 Drive**：把 `configs/pro_config.json` 中
   `adapters.colab_drive.drive_queue_dir` 从
   `D:\dsh\harness_pro\drive_queue\harness_jobs`
   改成 `G:\My Drive\harness_jobs`（或实际盘符下的目录），再把现有 `pending/done/failed/running` 迁过去。
5. **Colab 侧**：notebook 里 `drive.mount('/content/drive')` 后运行
   `python -m colab_worker.worker --queue-dir "/content/drive/MyDrive/harness_jobs"`，并保持页面/保活。

### 2.3 为什么没有继续硬绕

- Google Drive for Desktop 只有机器级安装器，winget 的 `--scope user` 明确返回无可用安装器；免管理员路径不存在。
- UAC 是 Windows 安全桌面，非管理员进程无法自动点击；本轮没有、也不应该尝试绕过。
- 登录/OAuth 和 Drive 文件系统服务都需要交互式桌面会话，脚本最多做到“安装完并拉起登录页”。

---

## 3. 本轮改动清单

- `harness/adapters/gemini_cdp.py`：`_CDPSession`、`DeepResearchCDPAdapter` 全流程、6 段 DR DOM JS、计划回退、稳定判定、报告提取、Drive 可选复制。
- `tests/test_deep_research_cdp.py`：新增 2 个离线回归测试。
- `README.md`：Deep Research 状态从“未接完”改为“真实端到端”；其他状态行同步。
- `COLAB_DR_PROBE.md`：顶部加“改造前/改造后”说明，避免旧结论误导。
- `harness_workspace/`：新增 `probe_dr_report*.py`、`probe_dr_extract.py`、`probe_dr_newtab.py`、`test_dr_live.py`、`test_dr_js.py`、`dr_live_run3.log` 等真实探测/验证脚本与日志。

## 4. 结论

- **Deep Research：四块都接进适配器，并用一次 677 秒的真实研究跑通“进入模式 → 计划确认 → 完成判定 → 报告提取”。** 上一轮手工打通的流程现在有代码、有产物、有回归测试。
- **Colab Drive：安装包已下载并校验，卡在 UAC；登录/挂载需要人工。** 没有虚报“已装好”。
