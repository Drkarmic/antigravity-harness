# Antigravity Harness

面向 Google Antigravity 的本地插件与 Python 工具集，提供零 Token 消耗的额度查询与「线上规划 + 本地执行」的混合编排能力。

---

## 项目定位与核心能力速览

| 核心能力 | 说明 | 触发方式 |
| --- | --- | --- |
| **零 Token 查额度** | 直接读取 Antigravity 本地登录凭据调用只读额度接口，展示与 **View Usage** 一致的分组额度（Gemini / Claude+GPT 的「每周」与「5 小时」额度），全程不与模型对话，不消耗 Token | 对话触发：「看下额度」「还剩多少」「Claude 还剩多少」「超了吗」<br>CLI：`harness-usage` / `python -m harness.usage` |
| **线上规划 + 本地执行** | 先由网页版 Gemini 调研并拆解任务，再交由本地 Antigravity CLI（`agy`）修改文件、执行命令，最后汇总输出执行报告 | 对话触发：「让 Gemini 先规划一下，需要改文件的交给本地执行」或 `/harness <需求>`<br>CLI：`harness-run` / `python -m harness.orchestrator` |

---

## 平台与前提条件

- **操作系统**：目前仅支持 **Windows**（额度查询需读取 Windows 凭据管理器中的 `gemini:antigravity` 条目）。
- **Python**：`>= 3.10`（CI 在 Python 3.11 验证）。
- **Antigravity 桌面端与 CLI**：
  - 需先在 Antigravity 桌面端完成一次登录，使凭据写入 Windows 凭据管理器。
  - 使用本地执行或安装插件需确保 `agy --help` 可正常运行，或在运行时通过 `--agy-binary` / `HARNESS_AGY_BINARY` 指定路径。
- **real 模式额外前提**：需提供 `cooper.py`（可通过 `--cooper-py` 或 `HARNESS_COOPER_PY` 指定；根目录已包含 `cooper.py` 等模块）及开启调试端口的 Chrome（`--remote-debugging-port=9222`）。仅验证链路可使用 `--mode mock`。

---

## 分步快速开始

### 第 1 步：克隆并安装

仓库已配置完整的包与根模块打包（`harness` 及 `cooper`、`cdp`、`pb`、`session`），**普通安装（`pip install .`）与可编辑安装（`pip install -e .`）均可正常打包和导入**：

```powershell
git clone https://github.com/Drkarmic/antigravity-harness
cd antigravity-harness

# 普通安装
pip install .

# 或开发者可编辑安装
pip install -e .
```

### 第 2 步：安装 Antigravity 插件

```powershell
agy plugin install .\antigravity-plugin
agy plugin list
```

> 若提示 `Access is denied`（Antigravity 桌面端正在占用旧版插件目录），先卸载再重新安装：
> ```powershell
> agy plugin uninstall harness
> agy plugin install .\antigravity-plugin
> ```

### 第 3 步：配置 OAuth 客户端（查额度必需）

额度查询需使用 Antigravity 的 OAuth 客户端 ID 与 Secret 刷新登录令牌。仓库**不包含**这两个值，请二选一提供：

- **方式 A：环境变量**
  ```powershell
  setx ANTIGRAVITY_OAUTH_CLIENT_ID "<client id>"
  setx ANTIGRAVITY_OAUTH_CLIENT_SECRET "<client secret>"
  ```
- **方式 B：本地配置文件** `harness/oauth_client.local.json`（已在 `.gitignore` 中忽略，不会提交）
  ```json
  {
    "oauth_client_id": "<client id>",
    "oauth_client_secret": "<client secret>"
  }
  ```

### 第 4 步：自定义配置与查找顺序

默认配置位于 `configs/pro_config.json`（不含任何个人路径）。**请勿直接修改该文件**，如需自定义请复制一份：

```powershell
copy configs\local_config.example.json configs\local_config.json
```

修改 `configs/local_config.json`（已被 git 忽略，路径支持 `~` 与 `%VAR%`，Windows 下也支持正斜杠 `/`）。配置文件按以下优先级查找，命中第一个即生效：

1. 命令行参数 `--config <路径>`
2. 环境变量 `HARNESS_CONFIG`
3. `configs/local_config.json`
4. `configs/pro_config.json`

常用环境变量覆盖项：

| 环境变量 | 作用 | 对应命令行参数 |
| --- | --- | --- |
| `HARNESS_CONFIG` | 配置文件路径 | `--config` |
| `HARNESS_AGY_BINARY` | `agy` 可执行文件路径 | `--agy-binary` |
| `HARNESS_COOPER_PY` | `cooper.py` 路径 | `--cooper-py` |
| `ANTIGRAVITY_OAUTH_CLIENT_ID` / `_SECRET` | 查额度用 OAuth 客户端凭据 | — |

---

## 常用命令速查表

| 场景 | 命令 | 说明 |
| --- | --- | --- |
| 查询额度（文本） | `python -m harness.usage` 或 `harness-usage` | 输出分组额度；`disabled` 表示 5 小时额度当前不生效，只看每周额度；失败时退出码为 `1` 并打印原因（绝不编造数字） |
| 查询额度（JSON） | `python -m harness.usage --json` | 输出结构化 JSON 供脚本解析 |
| 编排演练（mock） | `python -m harness.orchestrator --mode mock --request "列出这个目录的文件" --workdir .` | 不依赖真实浏览器与外部服务，快速验证链路 |
| 真实编排（real） | `python -m harness.orchestrator --mode real --request "<一句话需求>" --workdir <目标目录>` | 输出路由计划、各任务结果、Gemini 原文、最终总结与报告路径（`harness_workspace/runs/<run_id>/`） |
| 常见报错排查 | `No module named harness` / 缺少 OAuth / 读不到凭据 / 未找到 `agy` | 确认已执行 `pip install .` 或 `pip install -e .`、已配置 OAuth、已在 Antigravity 桌面端登录，且 `agy --help` 可用 |

---

## 目录结构与历史报告索引

```text
antigravity-harness/
├── harness/                  # 核心代码
│   ├── usage.py              # 额度查询入口（python -m harness.usage）
│   ├── antigravity_usage.py  # 读取本地凭据并调用只读额度接口
│   ├── orchestrator.py       # 编排入口（python -m harness.orchestrator）
│   ├── router.py / scheduler.py / blackboard.py  # 任务拆分、DAG 调度与运行记录
│   └── adapters/             # 后端适配器：Gemini 网页、agy CLI、NotebookLM、Colab
├── cooper.py / cdp.py / pb.py / session.py  # 根目录打包模块（随 pip install . 一并安装）
├── antigravity-plugin/       # Antigravity 插件（plugin.json + skills）
├── configs/                  # 默认配置与本地配置模板
├── tests/                    # pytest 单元测试
├── examples/ / tools/        # 示例与辅助脚本
└── docs/reports/             # 阶段性调研与开发报告归档
```

### `docs/reports/` 历史报告索引

| 报告文件 | 说明 |
| --- | --- |
| `docs/reports/ANTIGRAVITY_USAGE_REPORT.md` | Antigravity 额度接口与本地凭据调研报告 |
| `docs/reports/COLAB_DR_PROBE.md` | Colab Deep Research 探测记录 |
| `docs/reports/FEATURES_REPORT.md` | 功能特性调研与验证报告 |
| `docs/reports/PLUGIN_REPORT.md` | Antigravity 插件机制调研报告 |
| `docs/reports/QUOTA_REPORT.md` | 配额与额度限制测试报告 |
| `docs/reports/REPORT.md` | 阶段性综合报告 |
| `docs/reports/REPORT_CONV.md` | 会话与交互流程记录报告 |
| `docs/reports/ROUND_DR_DRIVE.md` | Deep Research 与 Drive 联动测试记录 |
| `docs/reports/USAGE_PLUGIN_REPORT.md` | 额度查询插件集成报告 |
| `docs/reports/USAGE_REPORT.md` | 额度查询实现与验证报告 |

---

## 测试、安全边界与许可

### 运行测试

```powershell
pip install -e ".[test]"
python -m pytest
```

### 安全边界

- 额度查询仅调用**只读**额度接口，从不调用 `generateContent`、`countTokens` 等会产生用量的接口。
- `access token`、`refresh token` 和 `client secret` 绝不会出现在控制台输出、日志或 JSON 结果中。

### 许可

本项目基于 [MIT License](LICENSE) 开源（Copyright (c) 2026 Chen Shangli (Drkarmic)）。
