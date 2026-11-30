# Harness 续作报告（2026-11-28 / 2026-11-29）

工作目录：`D:\dsh\harness`（由 `D:\dsh\harness_pro\normalized_harness` v0.1 复制续作，原目录保留）
会话：Gemini conv `b826c816fe22c80d`（"自动化工作流框架设计与实现"）

---

## 1. 用 cooper.py 从会话里捞回的上下文（问题一，原文）

> 问："简要复述我们在这个对话里对这套集成 harness 已有的设计决定和当前进度，分条列出，不要展开。"

**设计决定**
- 统一归一化契约：全部 5 个 Google AI Pro 工具均封装为 `health_check` + `submit / poll / fetch` 异步接口。
- 落盘传参黑板（Pass-by-Reference）：节点间不传大段文本，统一通过本地 Markdown/JSON 文件路径与 SHA-256 清单交接。
- 异步 DAG 与人工熔断：无依赖节点并行派发；遇 Cookie 失效、CDP 验证码或连续报错超过 2 次即暂停分支并落盘 `run_state.json`，支持 `--resume` 断点续跑。
- 三阶段接入路径：Phase 1（Antigravity CLI `agy --print` + 开源 NotebookLM MCP）→ Phase 2（Colab 200 CCU + 5 TB Drive 队列 Worker）→ Phase 3（本机已登录 Chrome 9222 CDP 接管 Gemini 网页版与 Deep Research）。
- 规范与呈现固化：已保存自定义技能 `pro-harness-orchestrator`，固定四段式汇报结构，并在右侧可视化工作台常驻长远路线图任务栏。

**当前进度**
- Phase 0 已在本机 Windows（`D:\dsh\harness_pro\normalized_harness`，v0.1 解压目录）实测通过：6 项单元测试、`dry-run` 四节点并行与黑板产物生成、模拟熔断及 `--resume` 续跑全部跑通（均为 mock 适配器）。
- 已交付重构后的右侧工作室风交互工作台、包含 9 项协议/API 测试与加固适配器的更新源码包，以及单文件本机环境自检脚本 `pro_harness_doctor.py`。
- 已提供 Phase 1–3 的 Windows 逐条安装命令与 `configs\pro_config.json` 字段对照；真实 Antigravity CLI、NotebookLM MCP、Colab Drive 队列与 Chrome CDP 尚未在本机完成实机联调。

---

## 2. 本地核对（不假设，只看磁盘）

- `D:\dsh\harness_pro\normalized_harness` 存在，含 `harness/`（protocol / blackboard / scheduler / 5 adapters）、`tests/`、`examples/`、`configs/`，与对话复述一致。
- v0.1 的 5 个适配器全部是"真实名字 + mock 数据"之前的状态：Gemini 只有 DOM 注入的 CDP 适配器，没有用上我们已做通的纯 Python 客户端。
- 本机 `agy.exe` 已存在（`C:\Users\26440\AppData\Local\agy\bin\agy.exe`），`D:\dsh\notebooklm-mcp` 已存在；但这两条链路本轮未实机联调。
- Chrome CDP 可用（cooper 取 cookie 成功）。

**判断：卡点不是 Phase 0 代码，而是"真实节点没有接进 DAG"。** 最便宜、风险最低的突破口就是把 Gemini 节点从 CDP-DOM 换成 `cooper.py`，先跑通一个真实两节点闭环。

---

## 3. 向会话追问下一步（问题二，原文）

> 问："补充一个已知条件：我们已经有纯 Python 的 Gemini 客户端 cooper.py（能 ask、能上传附件、能按 conv id 续聊，不依赖 Chrome CDP）。基于这个条件，Phase 1 实机联调下一步最具体可执行的动作是什么？按优先级列 5 条以内，每条指明改哪个文件、跑什么命令、验收标准。不要重复已完成的 Phase 0 内容。"

1. **封装 `cooper.py` 为标准适配器**：新建 `harness/adapters/gemini_cooper.py`，实现 `GeminiCooperAdapter`，把上游产物传给 cooper 并把回复落盘；验收：`health_check()=True`，`submit→poll→fetch` 得到非空真实回复并记录 conv id。
2. **接入 stage1 流水线与配置**：`configs/pro_config.json` 增加 `backend/cooper_path/conv_id`，`examples/run_pro_pipeline.py` 在 stage1 分支替换 mock；验收：原有测试全绿。
3. **装通 `agy --print`**：验收退出码 0 且打印非空回复。
4. **装通 NotebookLM MCP**：`auth check` 为 ok、`list` 至少 1 个笔记本、`tool_name` 与 server 实际函数一致。
5. **三真实节点联动**：`stage1` 跑出 `research.md / plan.md / antigravity_report.md` 三份真实非空产物，manifest 记录 SHA-256。

其中第 1、2、5 条本轮直接执行；第 3、4 条属于外部工具实机联调，留作下一轮（本轮已确认二进制/仓库存在，但未冒充实测）。

---

## 4. 本轮实际改动

| 文件 | 改动 |
| :--- | :--- |
| `harness/adapters/gemini_cooper.py` | 新增 `GeminiCooperAdapter`：import 真实 `cooper.py`；`health_check` 检查模板 + CDP；`submit` 读黑板 manifest、内联上游产物（可截断）、异步跑 `cooper.ask`；`poll` 把 401/403/CAPTCHA 映射为 `NEEDS_HUMAN`；`fetch` 返回落盘 md；同时写 `<job>.json` 与 `conv_log.jsonl` |
| `harness/adapters/__init__.py` | 导出新适配器 |
| `configs/pro_config.json` | `gemini_web` 增加 `backend=cooper`、`cooper_py`、`conv_id`、`timeout_sec`、`max_artifact_chars` |
| `examples/run_pro_pipeline.py` | 新增 `--mode gemini-real` 与 `build_gemini_real_dag`（design → implementation 两节点真实 DAG） |
| `tests/test_gemini_cooper.py` | 4 项离线单测：健康检查、submit/poll/fetch、产物截断、鉴权失败转 NEEDS_HUMAN |
| `tools/run_generated.py` | 从 Gemini 产物中抽出 ```python 代码块并真实执行，作为验收工具 |
| `README.md` | 增加 0.5 节真实 Gemini 闭环用法与 `attach+conv` 限制说明 |

---

## 5. 验证输出（真实）

### 5.1 全量单测

```
Ran 10 tests in 1.350s
OK
```

（原 6 项 + 新增 4 项）

### 5.2 真实健康检查

```
HealthStatus(adapter_name='gemini_web', healthy=True,
             reason='cooper_ok template=aid0_template.json conv=new', remediation='')
```

### 5.3 真实两节点 DAG（run 01）

```
[HARNESS] run_id=real_gemini_01 status=completed
  - node_g1_design: done (attempts=1) -> ...\artifacts\gemini_web_7d9226aca1.md
  - node_g2_impl: done (attempts=1) -> ...\artifacts\gemini_web_54f1f2aa44.md
```

manifest 真实 SHA-256：

```
design_md sha256=36ad6055fb7a262b87436154ef871f9d253de9e24419d49fa0b5e0c5deb218ea size=667
impl_md   sha256=76dca43d071e0219eeda59f724bb5cb85cc881f48c8b8a87ba034e6fa82f59ca size=4491
```

**发现真实缺陷**：run 01 生成的 `retry_call` 自测用了 `nonlocal calls`，而 `calls` 定义在模块级 `if __name__ == "__main__":` 块中，直接执行报：

```
SyntaxError: no binding for nonlocal 'calls' found
```

这不是 harness 伪造成功，而是模型产物的真实 bug。据此把 node 2 的 prompt 加硬（禁止 `nonlocal` 引用 `__main__` 变量，计数器用 list 或类实例）后重跑。

### 5.4 真实两节点 DAG（run 02，prompt 加硬后）

```
[HARNESS] run_id=real_gemini_02 status=completed
  - node_g1_design: done (attempts=1) -> ...\artifacts\gemini_web_9486aa2f37.md
  - node_g2_impl: done (attempts=1) -> ...\artifacts\gemini_web_499b3b8ab9.md

design_md sha256=88abe48ed5fa21316606ba879f75403a3a710a02de01967b35bad6e407e86898 size=697
impl_md   sha256=73fca47b81c4643726edc3fd40d89f001f80580163df4bd0f6293b1b804b50e9 size=5242
```

抽出 node 2 的代码块并真实执行：

```
EXTRACTED 4832 chars -> ...\gemini_web_499b3b8ab9.py
STDOUT: All retry_call self-tests passed.
STDERR:
EXIT: 0
```

node 2 的输入 manifest 只含 `design_md` 的**路径 + 大小 + SHA-256 前缀**，证明黑板的 Pass-by-Reference 契约生效；适配器按路径读取后内联进 prompt，Gemini 的产物确实覆盖了 node 1 设计里的指数退避、异常分类、日志、返回值四点。

---

## 6. 下一步清单（按优先级）

1. **`--resume` 接真实节点**：当前真实 run 已是 completed；构造一次"node 2 触发 NEEDS_HUMAN → 人工处理后 `--resume` 只重跑 node 2"的真实演练（可临时把 conv id 改成非法值触发 403）。
2. **`agy --print` 真实节点**：用已存在的 `agy.exe` 跑 `agy --print "reply OK only"`，通过后把 node 3 从 mock 换真实，跑 design → impl → antigravity 三节点。
3. **NotebookLM MCP 握手**：按会话给的第 4 步跑 `uv run notebooklm auth check --test --json`、`notebooklm list`，再核对 `server.py` 的 tool 名，替换 node 1。
4. **续聊模式接入 DAG**：让 node 2 复用 node 1 返回的 `conv_id` 续聊（当前配置留空，每次新会话）。这样可以在同一上下文里迭代，但仍把产物落盘。
5. **`attach_mode` 实测**：新会话 + 单个附件路径走 `cooper.ask(attach_path=...)`，验证上传链路在适配器里也通。
6. **工作台/技能同步**：把本轮 `gemini-real` 模式与真实产物结构同步进 `pro-harness-orchestrator` 技能和右侧工作台路线图。

已知边界：
- `cooper.py` 不支持 `--attach` 与 `--conv` 同时使用；适配器已在 health_check 中显式拦截，续聊模式走内联。
- run 02 的 prompt 加硬属于"针对真实失败的正常加固"，不是假装第一次就成功；run 01 的失败产物保留在 `harness_workspace/runs/real_gemini_01/` 作为证据。
