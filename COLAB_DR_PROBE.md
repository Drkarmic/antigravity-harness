# Colab / Deep Research 摸底报告（2026-11-29 实测）

> **2026-11-29 17:15 更新**：本文第 2 节描述的是“改造前”状态。Deep Research 四块已在
> `DeepResearchCDPAdapter` 中实现并真实端到端跑通（677s，1360 字正文，28 条已用来源），
> 证据与改动见 `ROUND_DR_DRIVE.md`。第 1 节 Colab 仍受限于 Drive 未安装/未登录，状态未变。

本轮只摸这两个工具，结论全部来自真实命令输出，未跑通的部分明确标注。

环境事实：

- Chrome 158.0.8127.88 以 `--remote-debugging-port=9222 --user-data-dir=D:\dsh\harness_pro\cdp_profile` 运行，CDP `/json/version` 可达。
- Gemini 已登录 Pro（侧栏显示 `Miyamizu Mitsuha / Pro`），当前 10 个 gemini 标签页。
- 本机**没有** Google Drive 挂载：`Get-PSDrive` 只有 C:/D:；`C:\Program Files\Google\Drive File Stream` 不存在；`~/Google Drive`、`G:`、`H:` 均不存在。
- 本机**没有** Colab 相关包：`google.colab=False, googleapiclient=False, pydrive2=False`。
- 本机**没有** `colab_worker` 进程在跑。

---

## 1. Colab：协议能跑，但跑在本机，不是 Colab

### 1.1 代码结构（事实）

- `harness/adapters/colab_drive.py`（178 行）：`submit` 把输入清单复制到 `payloads/`、任务 JSON 写 `pending/`；`poll` 依次看 `done/ -> failed/ -> running/ -> pending/`；`fetch` 只从内存 `_output_paths` 取结果。
- `colab_worker/worker.py`（154 行）：`pending/*.json` 原子 rename 到 `running/`；有 `script_rel` 就跑脚本（固定传 `--input/--output`），没有就跑内置 benchmark（`nvidia-smi` + Python/平台信息）；结果写 `done/<job>_metrics.json` 与 `done/<job>.json`。
- 队列目录配置：`D:\dsh\harness_pro\drive_queue\harness_jobs`，是一个**普通本地目录**，不是 Google Drive 同步目录。

### 1.2 本机端到端实测（真实输出）

命令：`python harness_workspace\test_colab_e2e.py`
（adapter.submit -> 本机手动跑一次 `python -m colab_worker.worker --once` -> adapter.poll -> fetch）

```text
HEALTH: True | queue_dir=D:\dsh\harness_pro\drive_queue\harness_jobs, pro_budget=200 CCU/mo
SUBMITTED: colab_7141a3d47b
POLL#1: pending 0.1 Queued in Google Drive /jobs/pending/
--- pending file ---
{ "job_id": "colab_7141a3d47b", "task_type": "hello_print", ..., "script_rel": "" }
WORKER rc= 0
WORKER out: [colab-worker] watching ...\pending ...
[colab-worker] completed colab_7141a3d47b -> colab_7141a3d47b_metrics.json
POLL#2: done 1.0 Colab job completed {'ccu_estimate': 0.0}
FETCH: ...\colab_real_output\colab_7141a3d47b_metrics.json
ARTIFACT:
{
  "job_id": "colab_7141a3d47b",
  "task_type": "hello_print",
  "accelerator": { "python": "3.14.7", "platform": "Windows-11-10.0.26200-SP0",
                   "gpu_available": true, "gpu_name": "NVIDIA GeForce RTX 5060 Laptop GPU, 8151 MiB" },
  "elapsed_sec": 0.315, ...
}
```

结论：

- **队列协议本身是通的**：submit → pending → worker 认领 → done → artifact → fetch，全链路真实跑过。
- 但产物里的 `platform` 是 `Windows-11-...`、GPU 是 RTX 5060 Laptop —— **执行者是本机，不是 Colab**。
- “投递一个打印 hello 的任务”**没有实现**：worker 对无脚本任务只会跑 benchmark，`instruction` 字段完全没被使用；要打印 hello 必须自己塞一个脚本，并且脚本要接受 `--input/--output`。

### 1.3 真正卡在哪（按阻塞强度排序）

1. **没有 Drive 同步目录**：`drive_queue_dir` 是本地路径，Colab 看不到。必须先装 Drive for Desktop（把 `D:\dsh\harness_pro\drive_queue` 指到同步盘内），或改成 `G:\My Drive\harness_jobs` 之类。
2. **没有常驻 worker**：worker 必须在一个 Colab notebook 里 `drive.mount` 后手动 `!python worker.py --queue-dir ...` 启动；Colab 断线/关页就没了。代码里没有任何“启动 Colab runtime / 保活”的能力。
3. **没有凭据/API 通道**：本机无 `googleapiclient`/OAuth token；Colab 也没有公开的“提交作业”API（Consumer Colab 无 API；要 API 得走 Colab Enterprise/Vertex，需 GCP 项目 + 服务账号，是另一套东西）。
4. 语义缺口：无通用任务执行通道（只有 benchmark 或自带脚本）；`ccu_estimate` 恒 0，没有 CCU 计费；pending 任务无超时/心跳，worker 挂了任务永远停在 pending。
5. `health_check` 只判断 `drive_queue_dir.parent` 存在，**必然返回 healthy**，不校验是否真的挂了 Drive、是否有 worker 在线（上面输出就是假阳性）。

### 1.4 判定与工作量

- 判定：**代码基本完整、协议可用，卡在“运行环境”而不是“没实现”**。
- 要变成真 Colab：
  - 最小路径（不改代码，约 10–20 分钟人工）：装 Drive for Desktop → 改配置指向 Google Drive 内的目录 → 在 Colab notebook 里 mount + 起 worker → 保持页面/保活。可靠性低（Colab 会回收 runtime）。
  - 工程化路径（0.5–1 天）：加 worker 心跳/租约、pending 超时、CCU 记账、任务脚本约定、健康检查真实探测；自动化启动 Colab 仍需人工或 GCP。

---

## 2. Deep Research：不是“没跑过”，是“根本没接完”

### 2.1 代码事实

`harness/adapters/gemini_cdp.py` 里 `DeepResearchCDPAdapter` 只有 21 行：

```python
class DeepResearchCDPAdapter(GeminiWebCDPAdapter):
    name = "deep_research"
    def submit(...):
        merged = {"response_wait_sec": 180, **(params or {})}
        return await super().submit(...)
```

即：**它 = Gemini 网页版普通对话 + 睡 180 秒**。它没有：

1. 选择 Deep Research 模式（真实 UI 在 `上传和工具 → 更多工具 → Deep Research`）；
2. 处理 Deep Research 的“研究计划”确认（真实流程会先生成计划，必须点 `开始研究`）；
3. 等待研究完成（真实耗时数分钟，期间页面持续检索；完成后才有报告和导出）；
4. 使用 `drive_export_dir`（构造参数存下来了，**全文件从未读取**），也没有 Docs/Drive 导出。

### 2.2 as-shipped 实测（真实失败输出）

命令：`python harness_workspace\test_dr_as_is.py`（query = “只回复两个字：收到”）

```text
HEALTH: True | tabs=10
SUBMITTED: deep_research_a7998d3668
POLL#1: running 0.5 CDP task running
POLL#2: failed 1.0 Gemini Web DOM 注入失败（前端选择器可能已更新）: {'ok': False, 'reason': 'send_button_not_found'}
FETCH ERR: CDP job deep_research_a7998d3668 is not completed.
```

原因已定位（不是“页面结构大改”）：发送按钮选择器只匹配英文
`button[aria-label*="Send"], button.send-button`，而当前 UI 是中文，按钮 `aria-label="发送"`。
另外 `DeepResearchCDPAdapter.__init__` 连 `target_url_prefix` 都不接受，永远选第一个 Gemini 标签页。

### 2.3 修掉两个明确 bug 后，普通对话链路真通了

改动（`harness/adapters/gemini_cdp.py`）：

1. 发送按钮改为多语言选择器并轮询等待出现（`发送` / `Send` / `送信` / `.send-button`）；
2. `DeepResearchCDPAdapter.__init__` 增加 `target_url_prefix` 透传。

复测（同一脚本，`response_wait_sec=8`）：

```text
HEALTH: True | tabs=10
SUBMITTED: deep_research_5cd661406c
POLL#1..9: running 0.5 CDP task running
POLL#10: done 1.0 completed
FETCH: ...\dr_real_output\deep_research_5cd661406c_output.md
HEAD: # Gemini Web Output (deep_research_5cd661406c)

收到
```

注意：这证明的是 **gemini_web 普通对话**能发能收，**不是 Deep Research**——同一份代码仍然把普通聊天回复当成 DR 产物落盘。

### 2.4 真实 Deep Research 流程已经手工打通（关键证据）

用 CDP 真实鼠标/JS 驱动同一个已登录 Chrome：

1. 新会话 → `上传和工具` → `更多工具` → 点 `Deep Research`；
2. 输入“简述 Deep Research 的用途”并发送；
3. 约 10 秒后页面生成研究计划，按钮出现 `修改方案` / `开始研究`；
4. 点 `开始研究` 后进入检索状态（`停止回答` 按钮出现）；
5. 页面开始滚动真实检索来源（`openai.com`、`blog.google`、`community.openai.com`、`perplexity.ai` 等），研究**正在运行**。

实测片段：

```text
bottom: "... (4) 考察 Deep Research 的适用边界与使用局限 ... 分析结果 生成报告 只需要几分钟就可以准备好 修改方案 开始研究 ..."
buttons: [{aria:"修改研究方案"}, {aria:"开始研究"}, {aria:"取消选择“Deep Research”"}]

+20s: "你说 开始研究 ... 我这就开始。研究完成后，我会告诉你。... 正在开始搜索…"
buttons: [{aria:"修改研究方案", dis:true}, {aria:"开始研究", dis:true}, {aria:"停止回答"}]
```

这说明：**账号、网络、Pro 权益、页面流程都可用**，缺的纯粹是适配器代码。

### 2.5 缺的 4 块 + 工作量估计

| 缺块 | 内容 | 估计 |
| :--- | :--- | :--- |
| 模式选择 | 通过工具菜单进入 DR，检测 chip/模式已切换 | 1–2 h（浮层菜单状态不稳，要处理 hover/已开/未开） |
| 计划确认 | 等 `开始研究` 出现并点击；等不到要能返回计划文本 | 0.5–1 h |
| 完成判定 | `停止回答` 消失 + 报告正文出现 + 文本稳定，而不是固定 sleep 180s | 1–2 h |
| 结果导出 | 从页面提取报告；`drive_export_dir` 要么实现“导出到 Docs 再下载”，要么删掉 | 2–4 h（导出依赖 Drive 挂载，本机没有） |

合计约 **0.5–1 个工作日**，主要风险是 Gemini 前端选择器漂移（本轮已亲历菜单开合不稳定）。

---

## 3. 本轮改动清单

- `harness/adapters/gemini_cdp.py`
  - 发送按钮：多语言 + 轮询等待（修 `send_button_not_found`）。
  - `DeepResearchCDPAdapter.__init__` 增加 `target_url_prefix`。
- 只做了这两个最小修复，**没有**改 DR 的流程逻辑（避免造出“看起来能用”的假实现）。
- 新增一次性探测/测试脚本（`harness_workspace/`）：`test_colab_e2e.py`、`test_dr_as_is.py`、`probe_dr_*.py`、`probe_gemini_*.py`。

## 4. 下一轮建议（按优先级）

1. 取回本轮真实 DR 研究结果（会话 `app/6b9c0a789615f73a` 还在跑），确认报告 DOM 结构和导出入口。
2. 按 2.5 实现 DR 四块，先做到“能发起 + 能拿到报告文本”，导出后置。
3. Colab 要么接受“人工挂 Drive + 手工起 worker”的最小路径，要么明确放弃真 Colab、只保留本机队列语义。
